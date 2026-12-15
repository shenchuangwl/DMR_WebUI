"""引擎模式的角色和准入（操作层）：权限矩阵的每一格，加上拒绝之后「什么都没动」。

两种角色（项目总开发师 ``developer``、投资人 ``investor``），旧账号 ``admin`` 按投资人，本机令牌算项目总开发师。
只有「启动」「切换模型」判角色；停止、平仓、全平任何角色都能做。判定只在引擎模式（``deps.engine`` 不是 None）。

先后：操作号去重 → 允许表 → 席位 → 角色 → 口令 → 版本。切换的三个入口是 席位 → 角色 → 其余。

用 ``engine_ops_kit`` 的世界（真的账本、模型状态、操作登记、写入器、指令通道，假的引擎账本和假引擎）。
各种账号的会话一律用这里的 ``who()`` 造（它把角色明写上去），不依赖 ``World.session()`` 缺省给不给角色。
"""
from __future__ import annotations

import dataclasses
import logging

import pytest

from dmr_kernel.core.configdefs import ROLE_DEVELOPER
from dmr_kernel.core.types import Gate, Model, OperationStatus, OperationType, OpLock
from dmr_kernel.ledger import repo_audit
from dmr_kernel.ops import common
from dmr_kernel.ops.common import Caller, OpRejected, admit, forbidden, require_role, role_text
from engine_ops_kit import NOW, engine_world
from tests.unit.bridge.bridge_kit import make_engine

ACCOUNTS = {
    # 叫法 → (操作人, 会话号, 账号表里的角色)
    "developer": ("dev1", 11, "developer"),
    "investor": ("inv1", 12, "investor"),
    "admin": ("old1", 13, "admin"),
}
EVERYONE = ("developer", "investor", "admin", "cli")
MAY_START = ("developer", "cli")
MAY_NOT_START = ("investor", "admin")
ROLE_REFUSALS = {
    "investor": "这个操作需要项目总开发师账号；当前账号 inv1 的角色是投资人（investor）",
    "admin": "这个操作需要项目总开发师账号；当前账号 old1 的角色是投资人（admin）（这是旧账号，请用 create-operator --role 重建）",
}
NO_SEAT = "需要持有操作席位：请先申请席位"
TOKEN_CANNOT_SWITCH = "切换模型只能由持有操作席位的会话进行，本机令牌不能切换"
LIVE_TOKEN_REFUSAL = "引擎是真实模式：启动必须由项目总开发师登录后在网页上按，并输入口令；本机令牌不能代按"
CLOSED_ROW = {"symbol": "EULUSDT", "side": "long", "result": "closed", "order_id": "9", "reason": None,
              "remaining_amount": 0.0}


@pytest.fixture
def world(tmp_path):
    with engine_world(tmp_path) as built:
        yield built


def who(world, kind: str, *, seat: bool = True, checked: bool = True) -> Caller:
    """这种账号发起操作时的主体。会话缺省持有席位、刚校验过口令；本机令牌没有这两样。"""
    if kind == "cli":
        return world.cli()
    operator, session_id, role = ACCOUNTS[kind]
    return dataclasses.replace(world.session(operator=operator, session_id=session_id, seat=seat, checked=checked),
                               role=role)


def version(world) -> int:
    return world.modelstate.current().version


async def audit_count(world) -> int:
    return len(await world.ledger.read(repo_audit.recent, limit=200))


async def footprint(world) -> tuple:
    """拒绝前后拿来比的一组东西：闸、生效模型、模型状态版本、操作锁、指令文件、设置文件、审计条数。"""
    state = world.modelstate.current()
    return (state.gate, state.active_model, state.version, state.op_locks, tuple(world.command_names()),
            world.settings(), await audit_count(world))


def assert_role_refusal(error: OpRejected, kind: str) -> None:
    assert (error.status, error.code) == (403, "forbidden")
    assert error.message == ROLE_REFUSALS[kind]
    assert error.body() == {"code": "forbidden", "message": ROLE_REFUSALS[kind], "required_role": "developer",
                            "role": "investor"}


# ====================================================================== 主体上的角色


def test_the_caller_carries_the_role_and_the_local_token_counts_as_developer():
    assert Caller(operator="alice").role is None                       # 不给就是空：按投资人算（见下）
    assert Caller.cli() == Caller(operator="cli", role="developer")
    assert Caller.cli().is_session is False and Caller.cli().holds_seat is False
    assert [field.name for field in dataclasses.fields(Caller)][-1] == "role"      # 加在末尾，前面的位置参数不变


def test_forbidden_is_a_403_with_extra_fields():
    error = forbidden("不许", required_role="developer", role="investor")
    assert (error.status, error.code, error.message) == (403, "forbidden", "不许")
    assert error.body() == {"code": "forbidden", "message": "不许", "required_role": "developer", "role": "investor"}


@pytest.mark.parametrize("stored, expected", [
    ("developer", "当前账号 amy 的角色是项目总开发师（developer）"),
    ("investor", "当前账号 amy 的角色是投资人（investor）"),
    ("admin", "当前账号 amy 的角色是投资人（admin）（这是旧账号，请用 create-operator --role 重建）"),
    ("Developer", "当前账号 amy 的角色是投资人（Developer）（这是旧账号，请用 create-operator --role 重建）"),
    (" developer", "当前账号 amy 的角色是投资人（ developer）（这是旧账号，请用 create-operator --role 重建）"),
    ("", "当前账号 amy 的角色是投资人（）（这是旧账号，请用 create-operator --role 重建）"),
    (None, "当前账号 amy 的角色是投资人（未设置）（这是旧账号，请用 create-operator --role 重建）"),
    ("x" * 40, "当前账号 amy 的角色是投资人（" + "x" * 32 + "）（这是旧账号，请用 create-operator --role 重建）"),
])
def test_role_text_names_the_effective_role_and_the_stored_value(stored, expected):
    assert role_text("amy", stored) == expected


@pytest.mark.parametrize("stored", ["investor", "admin", "Developer", "developer ", "", None, "root", "DEVELOPER"])
def test_require_role_refuses_everything_that_is_not_exactly_developer(stored, caplog):
    caller = Caller(operator="amy", session_id=3, is_session=True, holds_seat=True, role=stored)
    with caplog.at_level(logging.WARNING, logger=common.__name__):
        with pytest.raises(OpRejected) as caught:
            require_role(caller, ROLE_DEVELOPER, what="start")
    error = caught.value
    assert (error.status, error.code) == (403, "forbidden")
    assert error.message.startswith("这个操作需要项目总开发师账号；当前账号 amy 的角色是投资人（")
    assert error.extra == {"required_role": "developer", "role": "investor"}
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1                                          # 内核日志记一条警告：操作人、接口、角色
    text = warnings[0].getMessage()
    assert "amy" in text and "start" in text and "investor" in text and "developer" in text


def test_require_role_lets_a_developer_and_the_local_token_through(caplog):
    with caplog.at_level(logging.WARNING, logger=common.__name__):
        assert require_role(Caller(operator="dev1", session_id=1, is_session=True, role="developer"),
                            ROLE_DEVELOPER) is None
        assert require_role(Caller.cli(), ROLE_DEVELOPER) is None
    assert caplog.records == []


# ====================================================================== 启动


@pytest.mark.parametrize("kind", MAY_START)
async def test_a_developer_and_the_local_token_may_start(world, kind):
    await world.begin()

    response = await world.startstop.start(who(world, kind), op_id="start-1", model_version=version(world))

    assert response["status"] == "succeeded" and response["result"]["gate"] == "running"
    assert world.gate() is Gate.RUNNING and world.settings()["gate"] == "running"
    record = await world.op("start-1")
    assert record.status is OperationStatus.SUCCEEDED and record.operator == who(world, kind).operator


@pytest.mark.parametrize("kind", MAY_NOT_START)
async def test_an_investor_cannot_start_and_nothing_moves(world, kind, caplog):
    await world.begin()
    before = await footprint(world)

    with caplog.at_level(logging.WARNING, logger=common.__name__):
        with pytest.raises(OpRejected) as caught:
            await world.startstop.start(who(world, kind), op_id="start-1", model_version=version(world))

    assert_role_refusal(caught.value, kind)
    assert await world.op("start-1") is None                           # 不占操作号、不进操作记录
    assert await footprint(world) == before                            # 闸、版本、锁、指令、设置文件、审计都没动
    assert world.gate() is Gate.STOPPED and world.settings()["gate"] == "stopped"
    assert world.events == [] and world.notifier.alerts == []
    assert [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING] == [
        f"角色不够，拒绝操作：操作人 {ACCOUNTS[kind][0]}，操作 start，角色 investor"
        f"（账号表里是 {ACCOUNTS[kind][2]!r}），需要 developer"]

    # 同一个操作号没有被占：项目总开发师拿它照样能启动
    response = await world.startstop.start(who(world, "developer"), op_id="start-1", model_version=version(world))
    assert response["status"] == "succeeded" and world.gate() is Gate.RUNNING


async def test_a_session_without_any_role_is_treated_as_an_investor(world):
    """主体上没有角色（空）不等于不判：按投资人。"""
    await world.begin()
    nobody = Caller(operator="ghost", session_id=44, is_session=True, holds_seat=True,
                    reauth_ms=world.clock.now_ms())                    # 有席位、刚校验过口令，只是没有角色
    assert nobody.role is None

    with pytest.raises(OpRejected) as caught:
        await world.startstop.start(nobody, op_id="start-1", model_version=version(world))

    assert (caught.value.status, caught.value.code) == (403, "forbidden")
    assert caught.value.message == ("这个操作需要项目总开发师账号；当前账号 ghost 的角色是投资人（未设置）"
                                    "（这是旧账号，请用 create-operator --role 重建）")
    assert world.gate() is Gate.STOPPED and await world.op("start-1") is None


async def test_start_checks_come_in_the_fixed_order_table_seat_role_password_version(world):
    """先后：允许表 → 席位 → 角色 → 口令 → 版本。投资人只有在闸已停止、自己持有席位时才看到 403。"""
    await world.begin()
    stale = version(world) + 5

    with pytest.raises(OpRejected) as no_seat:                         # 席位先于角色
        await world.startstop.start(who(world, "investor", seat=False), op_id="s-1", model_version=version(world))
    assert (no_seat.value.status, no_seat.value.code, no_seat.value.message) == (409, "seat_required", NO_SEAT)

    with pytest.raises(OpRejected) as role_first:                      # 角色先于版本
        await world.startstop.start(who(world, "investor"), op_id="s-2", model_version=stale)
    assert_role_refusal(role_first.value, "investor")

    with pytest.raises(OpRejected) as developer_stale:                 # 项目总开发师过了角色，才轮到版本
        await world.startstop.start(who(world, "developer"), op_id="s-3", model_version=stale)
    assert developer_stale.value.code == "stale_version"

    await world.modelstate.set_gate(Gate.RUNNING, reason="测试：开闸")
    with pytest.raises(OpRejected) as running:                         # 允许表先于角色
        await world.startstop.start(who(world, "investor"), op_id="s-4", model_version=version(world))
    assert (running.value.status, running.value.code) == (409, "not_allowed")
    assert "项目总开发师" not in running.value.message
    for op_id in ("s-1", "s-2", "s-3", "s-4"):
        assert await world.op(op_id) is None


async def test_a_repeated_operation_number_is_answered_before_the_role_is_looked_at(world):
    """操作号去重排在最前：已经做完的启动，谁拿同一个操作号再问，得到的都是第一次的记录，不会再做一次。"""
    await world.begin()
    first = await world.startstop.start(who(world, "developer"), op_id="start-1", model_version=version(world))
    after = await footprint(world)

    again = await world.startstop.start(who(world, "investor"), op_id="start-1", model_version=version(world))

    assert again == first and await footprint(world) == after


# ====================================================================== 启动：引擎是真实模式


@pytest.fixture
def live_world(tmp_path):
    with engine_world(tmp_path) as built:
        built.engine_ledger.close()
        built.engine_ledger = make_engine(built.bridge_dir, mode="live", heartbeat_ms=NOW)   # 指向文件改指真实账本
        yield built


async def test_the_local_token_cannot_start_a_live_engine(live_world, caplog):
    world = live_world
    await world.begin()
    before = await footprint(world)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(OpRejected) as caught:
            await world.startstop.start(world.cli(), op_id="start-live", model_version=version(world))

    error = caught.value
    assert (error.status, error.code, error.message) == (403, "forbidden", LIVE_TOKEN_REFUSAL)
    assert await world.op("start-live") is None and await footprint(world) == before
    assert world.gate() is Gate.STOPPED and world.settings()["gate"] == "stopped"
    assert any("拒绝本机令牌的启动" in record.getMessage() and "cli" in record.getMessage()
               for record in caplog.records if record.levelno == logging.WARNING)


async def test_the_local_token_is_refused_on_a_live_engine_even_with_a_password_or_a_running_gate(live_world):
    world = live_world
    await world.begin()
    seen: list[str] = []

    async def verify(password: str) -> None:
        seen.append(password)

    with pytest.raises(OpRejected) as with_password:                   # 带口令也不行：本机令牌没有口令可校验
        await world.startstop.start(world.cli(), op_id="start-live", model_version=version(world), password="pw",
                                    verify=verify)
    assert with_password.value.message == LIVE_TOKEN_REFUSAL and seen == []

    await world.modelstate.set_gate(Gate.RUNNING, reason="测试：开闸")
    with pytest.raises(OpRejected) as running:                         # 这一条排在准入之前：先于允许表
        await world.startstop.start(world.cli(), op_id="start-live", model_version=version(world))
    assert (running.value.status, running.value.message) == (403, LIVE_TOKEN_REFUSAL)
    assert await world.op("start-live") is None


async def test_a_developer_session_must_reenter_the_password_to_start_a_live_engine(live_world):
    world = live_world
    await world.begin()
    stale_developer = who(world, "developer", checked=False)

    with pytest.raises(OpRejected) as caught:
        await world.startstop.start(stale_developer, op_id="start-live", model_version=version(world))
    assert (caught.value.status, caught.value.code) == (403, "reauth_required")
    assert caught.value.message == "需要重新输入口令"
    assert await world.op("start-live") is None and world.gate() is Gate.STOPPED

    seen: list[str] = []

    async def verify(password: str) -> None:
        seen.append(password)

    live = await world.startstop.start(stale_developer, op_id="start-live", model_version=version(world),
                                       password="pw", verify=verify)
    assert seen == ["pw"] and live["status"] == "succeeded" and live["result"]["engine_mode"] == "live"
    assert world.gate() is Gate.RUNNING


@pytest.mark.parametrize("kind", MAY_NOT_START)
async def test_an_investor_is_refused_on_a_live_engine_before_any_password_is_checked(live_world, kind):
    world = live_world
    await world.begin()
    seen: list[str] = []

    async def verify(password: str) -> None:
        seen.append(password)

    with pytest.raises(OpRejected) as caught:                          # 角色先于口令：口令对不对都不看
        await world.startstop.start(who(world, kind, checked=False), op_id="start-live",
                                    model_version=version(world), password="pw", verify=verify)

    assert_role_refusal(caught.value, kind)
    assert seen == [] and await world.op("start-live") is None and world.gate() is Gate.STOPPED


async def test_the_local_token_may_start_a_dry_engine_and_an_unreadable_ledger_fails_the_self_check(world):
    """本机令牌不能代按只看「引擎是真实模式」这一件事：演练引擎照常能启动；读不到引擎账本时走到自检，自检不过。"""
    await world.begin()
    world.hide_ledger()

    with pytest.raises(OpRejected) as caught:
        await world.startstop.start(world.cli(), op_id="start-1", model_version=version(world))

    assert (caught.value.status, caught.value.code) == (409, "not_allowed")
    assert caught.value.message.startswith("启动自检未通过：")
    assert world.gate() is Gate.STOPPED


# ====================================================================== 停止、平仓、全平：任何角色都能做


@pytest.mark.parametrize("kind", EVERYONE)
async def test_everyone_may_stop(world, kind):
    await world.begin(gate=Gate.RUNNING)

    response = await world.startstop.stop(who(world, kind), op_id="stop-1", model_version=version(world))

    assert response["status"] == "succeeded" and response["result"]["gate"] == "stopped"
    assert world.gate() is Gate.STOPPED and world.settings()["gate"] == "stopped"
    assert (await world.op("stop-1")).operator == who(world, kind).operator


@pytest.mark.parametrize("kind", EVERYONE)
async def test_everyone_may_stop_and_close_all(world, kind):
    await world.begin(gate=Gate.RUNNING)
    world.position("EUL/USDT", "long")
    fake = world.start_fake({"close_all": {"per_position": [CLOSED_ROW]}})

    response = await world.startstop.stop(who(world, kind), op_id="stop-ca", model_version=version(world),
                                          close_all=True)

    assert response["status"] == "succeeded" and response["result"]["close_all_op_id"] == "stop-ca:ca"
    inner = await world.finished("stop-ca:ca")
    assert inner.op_type is OperationType.CLOSE_ALL and inner.status is OperationStatus.SUCCEEDED
    assert [command["kind"] for command in world.sent()] == ["close_all"]
    assert world.sent()[0]["operator"] == who(world, kind).operator
    assert len(fake.executed) == 1 and world.gate() is Gate.STOPPED
    await world.close()


@pytest.mark.parametrize("kind", EVERYONE)
async def test_everyone_may_close_one_position(world, kind):
    await world.begin()
    pid = world.position("EUL/USDT", "long")
    fake = world.start_fake({"close_one": {"per_position": [CLOSED_ROW]}})

    response = await world.close_one.confirm(who(world, kind), op_id="close-1", position_id=pid, position_version=1)

    assert response["status"] == "succeeded" and response["result"]["outcome"] == "closed"
    assert [(command["kind"], command["symbol"], command["operator"]) for command in world.sent()] == [
        ("close_one", "EULUSDT", who(world, kind).operator)]
    assert fake.executed == ["close-1"]
    await world.close()


@pytest.mark.parametrize("kind", EVERYONE)
async def test_everyone_may_preview_and_confirm_a_partial_close(world, kind):
    await world.begin()
    pid = world.position("EUL/USDT", "long", amount=10.0, mark_price=1.5)
    world.rules.add("EULUSDT", step="1", min_notional="5")
    fake = world.start_fake({"partial_close": {"per_position": [dict(CLOSED_ROW, result="partial",
                                                                     remaining_amount=5.0)]}})

    preview = await world.partial.preview(who(world, kind), position_id=pid, ratio="0.5")
    assert preview["position_id"] == pid and preview["close_qty"] == "5"

    response = await world.partial.confirm(who(world, kind), op_id="part-1", position_id=pid,
                                           position_version=preview["position_version"],
                                           preview_qty=preview["live_qty"], close_qty=preview["close_qty"])

    assert response["status"] in ("succeeded", "partial"), response
    assert [(command["kind"], command["symbol"], command["operator"]) for command in world.sent()] == [
        ("partial_close", "EULUSDT", who(world, kind).operator)]
    assert fake.executed == ["part-1"]
    await world.close()


@pytest.mark.parametrize("kind", EVERYONE)
async def test_everyone_may_preview_and_confirm_close_all(world, kind):
    await world.begin()
    world.position("EUL/USDT", "long")
    fake = world.start_fake({"close_all": {"per_position": [CLOSED_ROW]}})

    preview = await world.close_all.preview("all_managed")             # 预览不分主体
    assert [record.symbol for record in preview["included"]] == ["EULUSDT"]

    record, is_new = await world.close_all.start(who(world, kind), op_id="ca-1", scope="all_managed",
                                                 model_version=preview["model_version"])

    assert is_new and record.operator == who(world, kind).operator
    done = await world.finished("ca-1")
    assert done.status is OperationStatus.SUCCEEDED
    assert [command["kind"] for command in world.sent()] == ["close_all"] and len(fake.executed) == 1
    await world.close()


# ====================================================================== 切换模型


async def test_a_developer_session_may_preview_cancel_and_confirm_a_switch(world):
    await world.begin(gate=Gate.RUNNING)
    world.start_fake()
    developer = who(world, "developer")

    first = await world.switch.preview(developer, op_id="pv-1", target="m2")
    assert first["target"] == "m2" and world.locks() == frozenset({OpLock.SWITCH_PREVIEW})
    assert await world.switch.cancel(developer, op_id="cancel-1") == {"cancelled": True}
    assert world.locks() == frozenset()

    second = await world.switch.preview(developer, op_id="pv-2", target="m2")
    record, payload = await world.switch.confirm(developer, op_id="sw-1", mode="keep",
                                                 model_version=second["model_version"])

    assert record.status is OperationStatus.SUCCEEDED and payload["active_model"] == "m2"
    assert world.modelstate.current().active_model is Model.M2 and world.gate() is Gate.STOPPED
    assert [(command["kind"], command["model"], command["operator"]) for command in world.sent()] == [
        ("switch_model", "m2", "dev1")]
    await world.close()


@pytest.mark.parametrize("kind", MAY_NOT_START)
async def test_an_investor_with_the_seat_cannot_preview_a_switch(world, kind, caplog):
    await world.begin(gate=Gate.RUNNING)
    before = await footprint(world)

    with caplog.at_level(logging.WARNING, logger=common.__name__):
        with pytest.raises(OpRejected) as caught:
            await world.switch.preview(who(world, kind), op_id="pv-1", target="m2")

    assert_role_refusal(caught.value, kind)
    assert await world.op("pv-1") is None and await footprint(world) == before
    assert world.locks() == frozenset()                                # 没有挂「切换预览中」锁
    assert world.gate() is Gate.RUNNING and world.settings()["gate"] == "running"   # 没有替别人停掉开仓
    assert any("switch_preview" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("kind", MAY_NOT_START)
async def test_an_investor_cannot_confirm_or_cancel_a_developers_preview(world, kind):
    await world.begin()
    world.start_fake()
    developer = who(world, "developer")
    previewed = await world.switch.preview(developer, op_id="pv-1", target="m2")
    before = await footprint(world)

    with pytest.raises(OpRejected) as confirm:
        await world.switch.confirm(who(world, kind), op_id="sw-1", mode="keep",
                                   model_version=previewed["model_version"])
    assert_role_refusal(confirm.value, kind)
    with pytest.raises(OpRejected) as cancel:
        await world.switch.cancel(who(world, kind), op_id="cancel-1")
    assert_role_refusal(cancel.value, kind)

    assert await world.op("sw-1") is None and await world.op("cancel-1") is None
    assert await footprint(world) == before                            # 预览还在，模型没换，没有指令
    assert world.locks() == frozenset({OpLock.SWITCH_PREVIEW}) and world.command_names() == []
    assert world.modelstate.current().active_model is Model.M1

    record, payload = await world.switch.confirm(developer, op_id="sw-1", mode="keep",       # 开发师照样能确认
                                                 model_version=previewed["model_version"])
    assert record.status is OperationStatus.SUCCEEDED and payload["active_model"] == "m2"
    await world.close()


async def test_an_investor_resending_a_developers_operation_number_is_refused_not_replayed(world):
    """切换的角色判定排在操作号去重之前：同一个操作号换一个投资人账号重发，被拒绝而不是重放。"""
    await world.begin()
    world.start_fake()
    developer = who(world, "developer")
    previewed = await world.switch.preview(developer, op_id="pv-1", target="m2")
    await world.switch.confirm(developer, op_id="sw-1", mode="keep", model_version=previewed["model_version"])
    sent = len(world.sent())

    for call in (world.switch.preview(who(world, "investor"), op_id="pv-1", target="m2"),
                 world.switch.confirm(who(world, "investor"), op_id="sw-1", mode="keep", model_version=1)):
        with pytest.raises(OpRejected) as caught:
            await call
        assert_role_refusal(caught.value, "investor")
    assert len(world.sent()) == sent
    await world.close()


@pytest.mark.parametrize("entry", ["preview", "confirm", "cancel"])
async def test_switch_checks_the_seat_before_the_role(world, entry):
    """本机令牌和没有席位的会话看到的仍是 409 ``seat_required``（现有规则），不是 403。"""
    await world.begin()
    before = await footprint(world)

    def call(caller: Caller):
        if entry == "preview":
            return world.switch.preview(caller, op_id="op-1", target="m2")
        if entry == "confirm":
            return world.switch.confirm(caller, op_id="op-1", mode="keep", model_version=version(world))
        return world.switch.cancel(caller, op_id="op-1")

    with pytest.raises(OpRejected) as token:                           # 本机令牌：算项目总开发师，也不能切换
        await call(world.cli())
    assert (token.value.status, token.value.code, token.value.message) == (409, "seat_required", TOKEN_CANNOT_SWITCH)

    for kind in ("developer", "investor", "admin"):                    # 没有席位的会话：不管什么角色都是「需要席位」
        with pytest.raises(OpRejected) as no_seat:
            await call(who(world, kind, seat=False))
        assert (no_seat.value.status, no_seat.value.code, no_seat.value.message) == (409, "seat_required", NO_SEAT)

    with pytest.raises(OpRejected) as investor:                        # 有席位的投资人：403
        await call(who(world, "investor"))
    assert_role_refusal(investor.value, "investor")
    assert await world.op("op-1") is None and await footprint(world) == before


# ====================================================================== 缺省模式不判角色


async def test_admit_does_not_look_at_the_role_outside_engine_mode(world):
    """``deps.engine`` 是 None（缺省模式）时，传了 ``role_required`` 也不判；同一个调用在引擎模式下被拒。"""
    await world.begin()
    investor = who(world, "investor")
    default_deps = dataclasses.replace(world.deps, engine=None, engine_tasks=None)

    admission = await admit(default_deps, investor, op_id="plain-1", op_type=OperationType.START, allowed_key="start",
                            model_version=version(world), role_required=ROLE_DEVELOPER)
    assert admission.is_new and admission.record.operator == "inv1"

    with pytest.raises(OpRejected) as caught:
        await admit(world.deps, investor, op_id="plain-2", op_type=OperationType.START, allowed_key="start",
                    model_version=version(world), role_required=ROLE_DEVELOPER)
    assert_role_refusal(caught.value, "investor")
    assert await world.op("plain-2") is None


async def test_admit_without_role_required_never_looks_at_the_role_in_engine_mode(world):
    """不传 ``role_required`` 的操作（停止、平仓、全平）在引擎模式下也不看角色。"""
    await world.begin()

    for index, kind in enumerate(("investor", "admin")):
        admission = await admit(world.deps, who(world, kind), op_id=f"free-{index}", op_type=OperationType.STOP)
        assert admission.is_new
    nobody = Caller(operator="ghost", session_id=9, is_session=True, holds_seat=True)
    assert (await admit(world.deps, nobody, op_id="free-9", op_type=OperationType.STOP)).is_new

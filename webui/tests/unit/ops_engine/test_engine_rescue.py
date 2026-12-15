"""引擎不在时三个平仓操作经应急平仓通道（P4 补充约定 X1 §3.3–§3.8、§11 V3）：``ops.common.run_engine_command`` 的分流、
``_rescue_close_gate``，「启动」「切换」在通道运行时的拒绝。

照 ``engine_ops_kit`` 的引擎模式世界（真的账本、模型状态、写入器、指令通道），门面上再挂一个 ``RescueChannel``：进程表、
命令行、启动命令都是假的，``sleep`` 是拨 ``ManualClock`` 的假函数；「通道」执行指令由 ``bridge_kit.FakeEngine`` 充当
（它读指令、写回执，和真的通道写同样的回执）。不起进程、不开端口；真的 ``real_systemctl_run`` 被公共夹具换掉。
"""
from __future__ import annotations

import asyncio
import os
import subprocess
from typing import Any

import pytest

from dmr_kernel.bridge.rescue import RescueChannel
from dmr_kernel.core.types import Gate, OperationStatus
from dmr_kernel.ops import common
from dmr_kernel.ops.common import OpRejected, run_engine_command
from dmr_kernel.ops.startstop import RESCUE_START_REFUSAL
from dmr_kernel.ops.switch import RESCUE_SWITCH_REFUSAL
from engine_ops_kit import NOW, cid, engine_world
from tests.unit.bridge.bridge_kit import write_json

ENGINE_PID, RESCUE_PID = 4242, 6161
ENGINE_CMD = "/venv/bin/python -B bit/bit_multi_main.py"
RESCUE_CMD = "/venv/bin/python -B bit/bit_multi_rescue.py"
UNIT = "dmr-engine-rescue.service"
COMMON_KEYS = {"engine", "command_op_id", "kind", "ack_status", "reason", "warnings", "mode", "finished_ms",
               "waited_ms", "message", "engine_link", "engine_link_reason"}
CLOSE_KEYS = COMMON_KEYS | {"outcome", "intent_id", "state", "filled_qty", "order_id", "remaining_amount", "position_closed"}
COMMAND_KEYS = ["op_id", "kind", "symbol", "side", "fraction", "model", "operator", "created_ms", "expires_ms"]
DETAIL_KEYS = {"unit", "launched", "launches", "engine_waited_ms", "start_waited_ms", "mode", "pid", "gate_closed",
               "problem"}
TAIL = "需要马上平仓请在 Binance 页面上操作"
R1 = f"引擎没在运行，应急平仓通道启动失败（Job failed: boom），指令没有发出。请联系项目总开发师；{TAIL}"
R2 = ("引擎没在运行，应急平仓通道 90 秒内没有就绪（没有看到通道的状态文件），指令没有发出。"
      f"请稍后重试或联系项目总开发师；{TAIL}")
R3 = ("引擎没在运行，应急平仓通道也没有在运行（本机设为手动启动），指令没有发出。"
      f"请项目总开发师在主机上启动应急平仓通道后重试；{TAIL}")
R4 = f"引擎没在运行，应急平仓通道启动后退出：连不上交易所，指令没有发出。{TAIL}"
R5 = f"引擎没在运行，应急平仓通道在运行但没有响应，指令没有发出。请联系项目总开发师（停掉通道单元后重试）；{TAIL}"
R6 = ("引擎进程占着锁，但还没有开始执行指令（正在启动或卡住），应急平仓通道拿不到锁，指令没有发出。"
      f"请一两分钟后重试；一直这样请联系项目总开发师，{TAIL}")


class Procs:
    def __init__(self) -> None:
        self.alive: set[int] = set()
        self.cmdlines: dict[int, str | None] = {}

    def add(self, pid: int, cmdline: str | None) -> None:
        self.alive.add(pid)
        self.cmdlines[pid] = cmdline

    def pid_alive(self, pid: int) -> bool:
        return pid in self.alive

    def cmdline_of(self, pid: int) -> str | None:
        return self.cmdlines.get(pid) if pid in self.alive else None


class Rig:
    """给 ``engine_world`` 的世界挂上通道对象和它的假依赖，并记下「关闸落盘」「启动」「写指令」的先后。"""

    def __init__(self, world, *, unit: str = UNIT, engine_alive: bool = False, returncode: int = 0,
                 stderr: str = "", ready_ms: int | None = 2000, on_launch=None) -> None:
        self.world = world
        self.procs = Procs()
        if engine_alive:
            self.procs.add(ENGINE_PID, ENGINE_CMD)
        self.events: list[str] = []
        self.ticks: list = []
        self.launches: list[list[str]] = []
        self.returncode, self.stderr, self.ready_ms, self.on_launch = returncode, stderr, ready_ms, on_launch
        self.channel = RescueChannel(root=world.layout.root, clock=world.clock, unit=unit, snapshot=world.facade.snapshot,
                                     ledger=world.ledger, notifier=world.notifier, run=self.run,
                                     pid_alive=self.procs.pid_alive, cmdline_of=self.procs.cmdline_of,
                                     sleep=self.sleep)
        world.facade.rescue = self.channel
        write_now = world.writer.write_now

        async def recorded_write_now(*args: Any, **kwargs: Any):
            wrote = await write_now(*args, **kwargs)
            self.events.append(f"write_now:{world.modelstate.current().gate.value}")
            return wrote

        world.writer.write_now = recorded_write_now

    def watch_sends(self) -> None:
        """在 ``start_fake`` 之后调：记下写指令的时刻。"""
        send = self.world.commands.send

        async def recorded_send(**command: Any):
            self.events.append(f"send:{command['kind']}")
            return await send(**command)

        self.world.commands.send = recorded_send

    def run(self, argv, **kwargs):
        self.launches.append(list(argv))
        self.events.append("launch")
        if self.on_launch is not None:
            self.on_launch(self)
        elif self.returncode == 0 and self.ready_ms is not None:
            due = self.world.clock.now_ms() + self.ready_ms
            self.ticks.append(lambda now: self.channel_up() if now >= due else None)
        return subprocess.CompletedProcess(argv, self.returncode, "", self.stderr)

    async def sleep(self, seconds: float) -> None:
        self.world.clock.advance(int(round(seconds * 1000)))
        for tick in list(self.ticks):
            tick(self.world.clock.now_ms())
        await asyncio.sleep(0)

    def status(self, **fields: Any) -> None:
        now = self.world.clock.now_ms()
        doc = {"schema": 1, "pid": RESCUE_PID, "started_ms": now, "heartbeat_ms": now, "loop_ms": now, "mode": "dry",
               "program": "short", "state": "ready", "step": None, "reason": None, "exit_code": None,
               "engine_boot_id": "boot-a", "commands_done": 0, "last_op_id": None, "unacked_ops": [],
               "idle_deadline_ms": now + 180_000, "rss_kb": 300_000}
        doc.update(fields)
        write_json(self.world.layout.root / "rescue_current.json", doc)

    def channel_up(self, **fields: Any) -> None:
        self.procs.add(RESCUE_PID, RESCUE_CMD)
        self.status(**fields)


@pytest.fixture
def world(tmp_path):
    with engine_world(tmp_path) as built:
        yield built


async def dead_engine(world, **kwargs) -> Rig:
    """引擎早就不在了（进程不在、心跳 70 秒前，链路是失联）；开仓闸是运行中。"""
    await world.begin(gate=Gate.RUNNING)
    rig = Rig(world, **kwargs)
    world.lose_engine(70_000)
    return rig


def entry(result: str, *, symbol: str = "EULUSDT", side: str = "long", remaining: float | None = 0.0) -> dict:
    return {"symbol": symbol, "side": side, "result": result, "order_id": "77", "reason": None,
            "remaining_amount": remaining}


def command_files(world) -> list[str]:
    return sorted(os.listdir(world.layout.commands)) if world.layout.commands.is_dir() else []


# ================================================================ 三种操作 × 引擎不在：关闸落盘 → 启动 → 写指令


async def test_close_one_with_the_engine_gone_closes_the_gate_starts_the_channel_then_writes(world):
    rig = await dead_engine(world)
    pid = world.position("EUL/USDT", "long")
    world.start_fake({"close_one": {"per_position": [entry("closed")]}})
    rig.watch_sends()

    response = await world.close_one.confirm(world.cli(), op_id="c-1", position_id=pid, position_version=1)

    assert response["status"] == "succeeded"
    result = response["result"]
    assert set(result) == CLOSE_KEYS | {"rescue"}
    assert result["message"] == "应急平仓通道已执行"
    assert set(result["rescue"]) == DETAIL_KEYS
    assert result["rescue"] == {"unit": UNIT, "launched": True, "launches": 1, "engine_waited_ms": 0,
                                "start_waited_ms": 2000, "mode": "dry", "pid": RESCUE_PID, "gate_closed": True,
                                "problem": None}
    assert rig.events == ["write_now:stopped", "launch", "send:close_one"]
    assert world.gate() is Gate.STOPPED
    reasons = await world.reasons()
    assert reasons[-1] == "应急平仓通道（操作 c-1，cli）"
    command = world.sent()[0]
    assert list(command) == COMMAND_KEYS
    now = world.clock.now_ms()
    assert command == {"op_id": "c-1", "kind": "close_one", "symbol": "EULUSDT", "side": "long", "fraction": None,
                       "model": None, "operator": "cli", "created_ms": now, "expires_ms": now + 55_000}
    audits = await world.audits("rescue.start")
    assert [(a.operator, a.target, a.after) for a in audits] == [("cli", UNIT, {"op_id": "c-1", "exit_code": 0,
                                                                                 "attempt": 1})]
    assert [a["kind"] for a in world.notifier.alerts] == ["engine_rescue_started"]
    await world.close()


async def test_partial_close_with_the_engine_gone_goes_through_the_channel(world):
    rig = await dead_engine(world)
    pid = world.position("EUL/USDT", "long", amount=10.0)
    world.start_fake({"partial_close": {"per_position": [entry("partially_closed", remaining=5.0)]}})
    rig.watch_sends()

    response = await world.partial.confirm(world.cli(), op_id="p-1", position_id=pid, position_version=1,
                                           preview_qty="10", close_qty="5")

    assert response["status"] == "succeeded"
    assert response["result"]["message"] == "应急平仓通道已执行"
    assert response["result"]["rescue"]["launched"] is True
    assert rig.events == ["write_now:stopped", "launch", "send:partial_close"]
    command = world.sent()[0]
    assert list(command) == COMMAND_KEYS and command["kind"] == "partial_close" and command["fraction"] == 0.5
    await world.close()


async def test_close_all_with_the_engine_gone_goes_through_the_channel(world):
    rig = await dead_engine(world)
    world.position("EUL/USDT", "long")
    world.start_fake({"close_all": {"per_position": [entry("closed")]}})
    rig.watch_sends()

    record, is_new = await world.close_all.start(world.cli(), op_id="ca-1", scope="all_managed",
                                                 model_version=world.modelstate.current().version)
    finished = await world.finished("ca-1")

    assert is_new and finished.status is OperationStatus.SUCCEEDED
    assert finished.result["message"] == "应急平仓通道已执行"
    assert finished.result["rescue"]["launched"] is True and finished.result["rescue"]["gate_closed"] is True
    assert rig.events[0] == "write_now:stopped"                       # 受理时已关闸并落盘
    assert rig.events[-2:] == ["launch", "send:close_all"]
    await world.close()


# ================================================================ 文字：换字的三句、R1–R6 原样


@pytest.mark.parametrize("plan, status, message", [
    ({"status": "partial", "reason": "some_positions_not_closed"}, "partial",
     "应急平仓通道只完成了一部分：some_positions_not_closed"),
    ({"status": "expired", "reason": "expired"}, "failed", "指令在应急平仓通道执行前已过期，没有执行"),
    # §11 V13 (5)（TP4）：rescue_close_only 给中文整句（不经换字，「（引擎没在运行）」原样）
    ({"status": "refused", "reason": "rescue_close_only"}, "rejected", "应急平仓通道只能平仓，不能执行这条指令（引擎没在运行）"),
    ({"status": "failed", "reason": "exchange_unreachable"}, "failed", "应急平仓通道没有执行成功：exchange_unreachable"),
    ({"status": "failed", "reason": "interrupted_outcome_unknown"}, "unknown",
     "应急平仓通道执行时中断或出错，结果未知：interrupted_outcome_unknown；请到持仓页和 Binance 页面核对"),
    ({"status": "weird"}, "unknown", "应急平仓通道回执的状态不认识（weird），结果未知：请到持仓页和 Binance 页面核对"),
    ({"status": "failed", "reason": "rescue_ledger_unwritable"}, "failed",
     "应急平仓通道没有执行成功：rescue_ledger_unwritable（引擎账本写不进去，这条指令没有执行、没有下单）"),
], ids=["partial", "expired", "refused", "failed", "failed-unknown", "weird", "ledger-unwritable"])
async def test_ack_sentences_say_rescue_channel(world, plan, status, message):
    rig = await dead_engine(world)
    rig.channel_up()
    world.start_fake({"close_one": plan})

    outcome = await run_engine_command(world.deps, op_id="t-1", kind="close_one", operator="cli", symbol="EULUSDT",
                                       side="long")

    assert outcome.status.value == status and outcome.result["message"] == message
    assert outcome.via == "rescue" and set(outcome.result) == COMMON_KEYS | {"rescue"}
    assert rig.launches == []
    await world.close()


async def test_the_timeout_sentence_says_rescue_channel_without_the_link_note(world):
    rig = await dead_engine(world)
    rig.channel_up()
    world.start_fake({"close_one": {"silent": True}})
    world.deps.wait_s = 0.3

    outcome = await run_engine_command(world.deps, op_id="t-2", kind="close_one", operator="cli", symbol="EULUSDT",
                                       side="long")

    assert outcome.status is OperationStatus.UNKNOWN and outcome.ack_wait == "timeout"
    assert outcome.result["engine_link"] == "lost"                    # 链路是失联，P4 会附注记；走通道不附
    assert outcome.result["message"] == "等了 0.3 秒没有收到应急平仓通道回执，结果未知：请到持仓页和 Binance 页面核对"
    await world.close()


async def test_a_timeout_listed_in_unacked_ops_gets_its_own_sentence(world):
    rig = await dead_engine(world)
    rig.channel_up(unacked_ops=["t-3"])
    world.start_fake({"close_one": {"silent": True}})
    world.deps.wait_s = 0.3

    outcome = await run_engine_command(world.deps, op_id="t-3", kind="close_one", operator="cli", symbol="EULUSDT",
                                       side="long")

    assert outcome.result["message"] == ("应急平仓通道已经执行了这条指令，但回执没能写出来（桥接目录写不了）："
                                         "结果请到持仓页和 Binance 页面核对")
    assert outcome.result["rescue"]["problem"] == "ack_unwritten"
    await world.close()


def _fail_with(problem: str):
    """R1–R6 的世界布置。"""
    def r1(world):
        return {"returncode": 1, "stderr": "Job failed: boom"}

    def r2(world):
        return {"ready_ms": None}

    def r3(world):
        return {"unit": "manual"}

    def r4(world):
        return {"on_launch": lambda rig: rig.status(state="failed", reason="exchange_unreachable", exit_code=1)}

    def r5(world):
        return {}

    def r6(world):
        return {"on_launch": lambda rig: rig.status(state="failed", reason="lock_busy", exit_code=3)}
    return {"R1": r1, "R2": r2, "R3": r3, "R4": r4, "R5": r5, "R6": r6}[problem]


@pytest.mark.parametrize("name, message, problem", [
    ("R1", R1, "launch_failed"), ("R2", R2, "not_ready"), ("R3", R3, "manual"),
    ("R4", R4, "channel_failed:exchange_unreachable"), ("R5", R5, "stuck"), ("R6", R6, "channel_failed:lock_busy"),
], ids=["R1", "R2", "R3", "R4", "R5", "R6"])
async def test_r1_to_r6_are_kept_word_for_word_and_no_command_is_written(world, name, message, problem):
    rig = await dead_engine(world, **_fail_with(name)(world))
    if name == "R5":
        rig.channel_up(loop_ms=world.clock.now_ms() - 60_000)
    world.start_fake()

    outcome = await run_engine_command(world.deps, op_id=f"r-{name}", kind="close_one", operator="cli",
                                       symbol="EULUSDT", side="long")

    assert outcome.status is OperationStatus.FAILED
    assert outcome.result["message"] == message                      # 「引擎没在运行」没有被换掉
    assert outcome.ack_wait == "not_sent" and outcome.command_op_id == "" and outcome.result["command_op_id"] == ""
    assert outcome.result["rescue"]["problem"] == problem and outcome.via == "rescue"
    assert command_files(world) == [] and world.sent() == []           # 没有留下任何指令文件
    assert world.gate() is Gate.STOPPED
    await world.close()


# ================================================================ 引擎在：和 P4 逐键相同


async def test_an_alive_engine_gets_the_command_exactly_as_before(world):
    await world.begin()
    rig = Rig(world, engine_alive=True)
    pid = world.position("EUL/USDT", "long")
    world.start_fake({"close_one": {"per_position": [entry("closed")]}})

    response = await world.close_one.confirm(world.cli(), op_id="c-9", position_id=pid, position_version=1)

    assert response["status"] == "succeeded"
    assert set(response["result"]) == CLOSE_KEYS                      # 没有 rescue 键
    assert response["result"]["message"] == "引擎已执行"
    assert rig.launches == [] and await world.audits("rescue.start") == []
    outcome = await run_engine_command(world.deps, op_id="c-10", kind="close_one", operator="cli", symbol="EULUSDT",
                                       side="long")
    assert outcome.via == "engine" and "rescue" not in outcome.result
    await world.close()


async def test_switch_model_never_goes_through_the_channel(world):
    rig = await dead_engine(world)
    world.start_fake({"switch_model": {"silent": True}})
    world.deps.wait_s = 0.2

    outcome = await run_engine_command(world.deps, op_id="sw-x", kind="switch_model", operator="alice", model="m2")

    assert rig.launches == [] and outcome.via == "engine" and "rescue" not in outcome.result
    assert world.sent()[0]["kind"] == "switch_model"                  # 照 P4：指令照写
    assert world.gate() is Gate.RUNNING                               # 通道判断没有碰闸
    await world.close()


@pytest.mark.parametrize("who", ["investor", "developer", "cli"])
async def test_every_kind_of_caller_can_close_through_the_channel(world, who):
    rig = await dead_engine(world)
    pid = world.position("EUL/USDT", "long")
    world.start_fake({"close_one": {"per_position": [entry("closed")]}})
    caller = world.cli() if who == "cli" else world.session(role=who, operator=f"u-{who}")

    response = await world.close_one.confirm(caller, op_id=f"c-{who}", position_id=pid, position_version=1)

    assert response["status"] == "succeeded" and response["result"]["rescue"]["launched"] is True
    assert len(rig.launches) == 1
    await world.close()


# ================================================================ §3.8：通道运行时的启动、切换、停止


@pytest.mark.parametrize("state, loop_age_ms", [("starting", 0), ("ready", 0), ("ready", 60_000)])
async def test_start_and_switch_are_refused_while_the_channel_runs(world, state, loop_age_ms):
    await world.begin()
    rig = Rig(world)
    previewed = await world.switch.preview(world.session(), op_id="pv-1", target="m2")
    rig.channel_up(state=state, loop_ms=world.clock.now_ms() - loop_age_ms)
    version = world.modelstate.current().version

    with pytest.raises(OpRejected) as start:
        await world.startstop.start(world.session(), op_id="st-1", model_version=version)
    assert (start.value.status, start.value.code) == (409, "not_allowed")
    assert start.value.message == RESCUE_START_REFUSAL == (
        "应急平仓通道正在运行，不能启动。等它退出（空闲约 3 分钟后自动退出）、引擎重新启动并自检通过之后再按启动")
    assert await world.op("st-1") is None                             # 不占操作号

    with pytest.raises(OpRejected) as preview:
        await world.switch.preview(world.session(), op_id="pv-2", target="m2")
    with pytest.raises(OpRejected) as confirm:
        await world.switch.confirm(world.session(), op_id="sw-1", mode="keep",
                                   model_version=previewed["model_version"])
    for refused in (preview, confirm):
        assert (refused.value.status, refused.value.code) == (409, "not_allowed")
        assert refused.value.message == RESCUE_SWITCH_REFUSAL == "应急平仓通道正在运行，不能切换模型"

    assert await world.switch.cancel(world.session(), op_id="cancel-1") == {"cancelled": True}   # 取消不拦
    await world.modelstate.set_gate(Gate.RUNNING, reason="测试：开闸，好让「停止」有事可做")
    stopped = await world.startstop.stop(world.cli(), op_id="stop-1", model_version=world.modelstate.current().version)
    assert stopped["status"] == "succeeded"                           # 停止照常
    await world.close()


async def test_without_a_running_channel_start_is_not_refused_by_x1(world):
    await world.begin()
    Rig(world, engine_alive=True)
    response = await world.startstop.start(world.session(), op_id="st-2", model_version=world.modelstate.current().version)
    assert response["status"] == "succeeded"
    await world.close()


async def test_a_second_close_on_the_same_position_is_still_409_while_the_first_waits(world):
    rig = await dead_engine(world)
    rig.channel_up()
    pid = world.position("EUL/USDT", "long")
    world.start_fake({"close_one": {"silent": True}})
    world.deps.wait_s = 30.0
    task = asyncio.ensure_future(world.close_one.confirm(world.cli(), op_id="c-a", position_id=pid,
                                                         position_version=1))
    while not world.command_names():
        await asyncio.sleep(0.01)

    with pytest.raises(OpRejected) as second:
        await world.close_one.confirm(world.cli(), op_id="c-b", position_id=pid, position_version=1)
    assert (second.value.status, second.value.code) == (409, "not_allowed")
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await world.close()


# ================================================================ §3.6 关闸函数


async def test_the_gate_function_closes_and_writes_once_and_never_raises(world, monkeypatch):
    await world.begin(gate=Gate.RUNNING)
    rig = Rig(world)
    assert await common._rescue_close_gate(world.deps, "g-1", "alice") is True
    assert world.gate() is Gate.STOPPED and rig.events == ["write_now:stopped"]
    assert world.settings()["gate"] == "stopped"
    assert await common._rescue_close_gate(world.deps, "g-2", "alice") is True
    assert rig.events == ["write_now:stopped"]                        # 已经是已停止：什么都不做

    async def broken(*args, **kwargs):
        raise RuntimeError("账本坏了")

    await world.modelstate.set_gate(Gate.RUNNING, reason="测试")
    monkeypatch.setattr(world.modelstate, "set_gate", broken)
    assert await common._rescue_close_gate(world.deps, "g-3", "alice") is False
    await world.close()


def test_engine_outcome_has_via_with_the_engine_default():
    assert common.EngineOutcome.__dataclass_fields__["via"].default == "engine"
    assert list(common.EngineOutcome.__dataclass_fields__)[-2:] == ["ack_wait", "via"]
    assert cid("x") == "x" and NOW > 0


# ================================================================ X1k-2（X1 §11 V11）

from dmr_kernel.bridge import rescue as rescue_mod  # noqa: E402

EXPIRED_ENGINE = "指令已经过期；引擎在等回执期间停止，这条指令可能已经执行了一部分：请到持仓页和 Binance 页面核对"
EXPIRED_CHANNEL = "指令已经过期；应急平仓通道在等回执期间退出，这条指令可能已经执行了一部分：请到持仓页和 Binance 页面核对"


def after_send(world, action) -> None:
    """在 ``start_fake`` 之后调：指令写出（假执行方已经当场看过一次指令目录）之后马上做 ``action``（可以是协程函数）。"""
    send = world.commands.send

    async def send_then(**command: Any):
        sent = await send(**command)
        done = action()
        if asyncio.iscoroutine(done):
            await done
        return sent

    world.commands.send = send_then


# ---------------------------------------------------------------- V11 (1)：操作层，指令已过期


async def test_v11_1_an_engine_that_dies_after_the_command_expired_ends_unknown_and_leaves_the_command(world, monkeypatch):
    monkeypatch.setattr(rescue_mod, "RESCUE_ACK_SLICE_S", 0.05)
    await world.begin(gate=Gate.RUNNING)
    rig = Rig(world, engine_alive=True)
    fake = world.start_fake({"close_one": {"silent": True}})      # 引擎取到了指令，还没回执

    async def engine_dies() -> None:
        await fake.stop()                                       # 进程没了：不会再回执
        rig.procs.alive.discard(ENGINE_PID)
        world.clock.advance(120_000)                            # 发现它没了的时候，指令（55 秒）已经过期
    after_send(world, engine_dies)
    world.deps.wait_s = 1.0

    outcome = await run_engine_command(world.deps, op_id="t-x1", kind="close_one", operator="cli", symbol="EULUSDT",
                                       side="long")

    assert outcome.status is OperationStatus.UNKNOWN
    assert outcome.result["message"] == EXPIRED_ENGINE              # 不经换字
    assert outcome.ack_wait == "timeout" and outcome.command_op_id == "t-x1"
    assert outcome.via == "rescue" and outcome.result["rescue"]["problem"] == "command_expired"
    [left] = command_files(world)                                # 指令文件仍在 control/commands/
    assert left.endswith("-t-x1.json")
    assert rig.launches == [] and await world.audits("rescue.start") == []
    assert world.alerts("engine_rescue_failed") == []
    assert world.gate() is Gate.STOPPED                           # 判出引擎不在：照样关闸
    await world.close()


async def test_v11_1_a_channel_that_exits_after_the_command_expired_ends_unknown(world, monkeypatch):
    monkeypatch.setattr(rescue_mod, "RESCUE_ACK_SLICE_S", 0.05)
    rig = await dead_engine(world)
    rig.channel_up()
    fake = world.start_fake({"close_one": {"silent": True}})

    async def channel_exits() -> None:
        await fake.stop()
        rig.procs.alive.discard(RESCUE_PID)
        rig.status(state="exited", reason="signal", exit_code=0)
        world.clock.advance(120_000)
    after_send(world, channel_exits)
    world.deps.wait_s = 1.0

    outcome = await run_engine_command(world.deps, op_id="t-x2", kind="close_one", operator="cli", symbol="EULUSDT",
                                       side="long")

    assert outcome.status is OperationStatus.UNKNOWN
    assert outcome.result["message"] == EXPIRED_CHANNEL
    assert outcome.ack_wait == "timeout" and outcome.result["rescue"]["problem"] == "command_expired"
    assert len(command_files(world)) == 1 and rig.launches == []
    await world.close()


# ---------------------------------------------------------------- V11 (2)：超时那一句写实际等了多少秒


async def test_v11_2_the_timeout_sentence_after_an_extended_wait_says_the_seconds_actually_waited(world, monkeypatch):
    monkeypatch.setattr(rescue_mod, "RESCUE_ACK_SLICE_S", 0.05)
    await world.begin(gate=Gate.RUNNING)
    rig = Rig(world, engine_alive=True)                            # 起通道：假时钟上 2 秒后就绪
    fake = world.start_fake({"close_one": {"silent": True}})

    async def engine_dies() -> None:
        await fake.stop()                                       # 引擎没了，通道起来之后也不回（没有执行方看指令目录）
        rig.procs.alive.discard(ENGINE_PID)
        world.clock.advance(48_000)                             # 心跳 48 秒前：不是刚死；指令（55 秒）还没过期
    after_send(world, engine_dies)
    world.deps.wait_s = 0.3

    outcome = await run_engine_command(world.deps, op_id="t-x3", kind="close_one", operator="cli", symbol="EULUSDT",
                                       side="long")

    assert outcome.status is OperationStatus.UNKNOWN and outcome.via == "rescue"
    assert outcome.result["message"] == "等了 2 秒没有收到应急平仓通道回执，结果未知：请到持仓页和 Binance 页面核对"
    assert len(rig.launches) == 1
    await world.close()


# ---------------------------------------------------------------- V11 (3)：prepare 自己出异常


async def test_v11_3_a_failing_judgement_still_writes_the_command_raises_one_alert_and_has_no_rescue_key(world,
                                                                                                         monkeypatch):
    rig = await dead_engine(world)
    world.start_fake({"close_one": {"silent": True}})
    world.deps.wait_s = 0.3

    async def broken() -> tuple[str, dict | None]:
        raise RuntimeError("状态文件读坏了")
    monkeypatch.setattr(rig.channel, "_channel", broken)

    outcome = await run_engine_command(world.deps, op_id="t-x4", kind="close_one", operator="cli", symbol="EULUSDT",
                                       side="long")

    assert outcome.via == "engine" and "rescue" not in outcome.result
    assert set(outcome.result) == COMMON_KEYS
    assert [c["op_id"] for c in world.sent()] == ["t-x4"]           # 指令照原路写出
    assert outcome.status is OperationStatus.UNKNOWN and outcome.ack_wait == "timeout"
    assert world.alerts("engine_rescue_failed") == [{
        "level": rescue_mod.AlertLevel.CRITICAL, "kind": "engine_rescue_failed",
        "message": "应急平仓通道的判断出错（RuntimeError），平仓指令已照原路交给引擎；引擎不在时这条指令不会执行，请联系项目总开发师",
        "dedupe_key": "engine_rescue_failed:t-x4"}]
    assert rig.launches == []
    await world.close()


# ---------------------------------------------------------------- V11 (10)：补测试


async def test_v11_10_a_failing_blocking_check_counts_as_no_channel_and_the_self_check_still_refuses(world,
                                                                                                    monkeypatch):
    await world.begin()
    rig = Rig(world)
    world.lose_engine(70_000)                                      # 引擎不在：心跳一项过不了

    async def broken() -> tuple[str, dict | None]:
        raise RuntimeError("状态文件读坏了")
    monkeypatch.setattr(rig.channel, "_channel", broken)
    assert await rig.channel.blocking() is None

    with pytest.raises(OpRejected) as start:
        await world.startstop.start(world.session(), op_id="st-x", model_version=world.modelstate.current().version)

    assert (start.value.status, start.value.code) == (409, "not_allowed")
    assert start.value.message.startswith("启动自检未通过：") and start.value.message != RESCUE_START_REFUSAL
    assert world.gate() is Gate.STOPPED
    await world.close()


@pytest.mark.parametrize("step", ["preview", "confirm"])
async def test_v11_10_an_investor_switching_while_the_channel_runs_gets_the_role_sentence(world, step):
    await world.begin()
    rig = Rig(world)
    rig.channel_up()
    investor = world.session(role="investor", operator="inv1")

    with pytest.raises(OpRejected) as refused:
        if step == "preview":
            await world.switch.preview(investor, op_id="pv-x", target="m2")
        else:
            await world.switch.confirm(investor, op_id="sw-x", mode="keep",
                                       model_version=world.modelstate.current().version)

    assert (refused.value.status, refused.value.code) == (403, "forbidden")
    assert refused.value.message == "这个操作需要项目总开发师账号；当前账号 inv1 的角色是投资人（investor）"
    assert refused.value.message != RESCUE_SWITCH_REFUSAL
    await world.close()


# ================================================================ 修补轮 FR-K（X1 §11 V12、V13）

from dmr_kernel.bridge import writer as writer_module  # noqa: E402

UNWRITTEN = "应急平仓通道已经执行了这条指令，但回执没能写出来（桥接目录写不了）：结果请到持仓页和 Binance 页面核对"
CLOSE_ONLY = "应急平仓通道只能平仓，不能执行这条指令（引擎没在运行）"


class ClosingFails:
    """``writer`` 模块的 ``os``：``close`` 先真的关掉再抛 ``OSError``（指令文件已经改名写好，``_send`` 的 ``finally`` 才出错）。"""

    def __getattr__(self, name: str) -> Any:
        return getattr(os, name)

    @staticmethod
    def close(fd: int) -> None:
        os.close(fd)
        raise OSError(5, "Input/output error")


# ---------------------------------------------------------------- V13 (1)（TS1）


async def test_frk_v13_1_a_channel_that_exits_with_the_command_unacked_ends_unknown_without_a_relaunch(world,
                                                                                                         monkeypatch):
    monkeypatch.setattr(rescue_mod, "RESCUE_ACK_SLICE_S", 0.05)
    rig = await dead_engine(world)
    rig.channel_up()

    def channel_exits() -> None:                                    # 执行完、回执写不出来就退出了；指令还没过期
        rig.procs.alive.discard(RESCUE_PID)
        rig.status(state="exited", reason="bridge_unwritable", exit_code=1, unacked_ops=["t-ts1"])
    after_send(world, channel_exits)
    world.deps.wait_s = 5.0
    loop = asyncio.get_running_loop()
    began = loop.time()

    outcome = await run_engine_command(world.deps, op_id="t-ts1", kind="close_one", operator="cli", symbol="EULUSDT",
                                       side="long")

    assert outcome.status is OperationStatus.UNKNOWN and outcome.ack_wait == "timeout"
    assert outcome.result["message"] == UNWRITTEN
    assert outcome.via == "rescue" and outcome.result["rescue"]["problem"] == "ack_unwritten"
    assert rig.launches == [] and await world.audits("rescue.start") == []
    assert world.alerts("engine_rescue_started") == [] and world.alerts("engine_rescue_failed") == []
    assert loop.time() - began < 4.0                                # 看到 unacked_ops 就结束，不等满 5 秒
    await world.close()


# ---------------------------------------------------------------- V12 (1)（X1k-2-R8）：操作层，手动档回退时已过期


async def test_frk_v12_1_manual_fallback_after_the_expiry_ends_with_the_engine_sentence(world, monkeypatch):
    monkeypatch.setattr(rescue_mod, "RESCUE_ACK_SLICE_S", 0.05)
    await world.begin(gate=Gate.RUNNING)
    rig = Rig(world, unit="manual", engine_alive=True)
    fake = world.start_fake({"close_one": {"silent": True}})

    async def engine_dies() -> None:
        await fake.stop()
        rig.procs.alive.discard(ENGINE_PID)
        world.clock.advance(120_000)                                # 发现它没了的时候指令（55 秒）已经过期
    after_send(world, engine_dies)
    world.deps.wait_s = 1.0

    outcome = await run_engine_command(world.deps, op_id="t-m1", kind="close_one", operator="cli", symbol="EULUSDT",
                                       side="long")

    assert outcome.status is OperationStatus.UNKNOWN and outcome.ack_wait == "timeout"
    assert outcome.result["message"] == EXPIRED_ENGINE              # 不是通用的超时句子，也不经换字
    assert outcome.via == "rescue" and outcome.result["rescue"]["problem"] == "command_expired"
    assert rig.launches == [] and world.alerts("engine_rescue_failed") == []
    assert world.gate() is Gate.STOPPED
    await world.close()


# ---------------------------------------------------------------- V12 (5)（X1k-2-R4）：操作层 via == "engine"


async def test_frk_r4_a_lock_busy_fallback_with_the_engines_ack_is_recorded_as_the_engine_without_a_rescue_key(
        world, monkeypatch):
    monkeypatch.setattr(rescue_mod, "RESCUE_ACK_SLICE_S", 0.05)
    await world.begin(gate=Gate.RUNNING)

    def lock_busy(rig: Rig) -> None:                                # 通道起来就报锁被占；下一秒引擎回来并写回执
        rig.status(state="failed", reason="lock_busy", exit_code=3)

        def engine_back(now: int) -> None:
            if ENGINE_PID not in rig.procs.alive:
                rig.procs.add(ENGINE_PID, ENGINE_CMD)
                write_json(world.layout.acks / "t-r4.json",
                           {"op_id": "t-r4", "kind": "close_one", "status": "ok", "reason": None, "mode": "dry",
                            "finished_ms": now, "per_position": [entry("closed")], "warnings": []})
        rig.ticks.append(engine_back)

    rig = Rig(world, engine_alive=True, on_launch=lock_busy)

    def engine_dies() -> None:
        rig.procs.alive.discard(ENGINE_PID)
        world.clock.advance(48_000)                                 # 不是刚死；指令（55 秒）还没过期
    after_send(world, engine_dies)
    world.deps.wait_s = 1.0

    outcome = await run_engine_command(world.deps, op_id="t-r4", kind="close_one", operator="cli", symbol="EULUSDT",
                                       side="long")

    assert outcome.status is OperationStatus.SUCCEEDED and outcome.result["message"] == "引擎已执行"
    assert outcome.via == "engine" and "rescue" not in outcome.result
    assert set(outcome.result) == COMMON_KEYS
    assert len(rig.launches) == 1
    await world.close()


# ---------------------------------------------------------------- V13 (4)（TS3）：写出文件之后才报 OSError


@pytest.mark.parametrize("route", ["engine", "rescue"])
async def test_frk_v13_4_an_os_error_after_the_command_file_was_written_is_unknown_not_failed(world, monkeypatch,
                                                                                              route):
    if route == "engine":
        await world.begin(gate=Gate.RUNNING)
        rig = Rig(world, engine_alive=True)
        doer = "引擎"
    else:
        rig = await dead_engine(world)
        rig.channel_up()
        doer = "应急平仓通道"
    monkeypatch.setattr(writer_module, "os", ClosingFails())

    outcome = await run_engine_command(world.deps, op_id="t-ts3", kind="partial_close", operator="cli",
                                       symbol="EULUSDT", side="long", fraction=0.5)

    assert outcome.status is OperationStatus.UNKNOWN and outcome.ack_wait == "error"
    assert outcome.result["message"] == (f"写指令时出错（OSError），详情见内核日志；指令已经写出，{doer}可能照常执行，"
                                         "请到持仓页和 Binance 页面核对；请先看持仓再操作")
    assert outcome.command_op_id == outcome.result["command_op_id"] == "t-ts3"
    [left] = command_files(world)
    assert left.endswith("-t-ts3.json")
    assert outcome.via == route and (("rescue" in outcome.result) == (route == "rescue"))
    assert rig.launches == []
    await world.close()


async def test_frk_v13_4_an_os_error_with_an_ack_already_written_is_unknown_too(world, monkeypatch):
    """文件已经被执行方取走归档、回执也写了（只剩回执可查）：同样当作已发出。"""
    await world.begin(gate=Gate.RUNNING)
    send = world.commands.send

    async def written_acked_then_error(**command: Any):
        sent = await send(**command)
        world.layout.commands_done.mkdir(parents=True, exist_ok=True)
        sent.path.rename(world.layout.commands_done / sent.path.name)
        write_json(world.layout.acks / f"{sent.command_op_id}.json", {"op_id": sent.command_op_id, "status": "ok"})
        raise OSError(5, "Input/output error")
    world.commands.send = written_acked_then_error

    outcome = await run_engine_command(world.deps, op_id="t-ts3b", kind="close_one", operator="cli", symbol="EULUSDT",
                                       side="long")

    assert outcome.status is OperationStatus.UNKNOWN and outcome.ack_wait == "error"
    assert outcome.command_op_id == "t-ts3b"
    await world.close()


async def test_frk_v13_4_an_os_error_before_anything_was_written_is_still_not_sent(world, monkeypatch):
    await world.begin(gate=Gate.RUNNING)

    async def unwritable(**command: Any):
        raise OSError(28, "No space left on device")
    world.commands.send = unwritable

    outcome = await run_engine_command(world.deps, op_id="t-ts3c", kind="close_one", operator="cli", symbol="EULUSDT",
                                       side="long")

    assert outcome.status is OperationStatus.FAILED and outcome.ack_wait == "not_sent"
    assert outcome.result["message"] == "指令文件写不进去（OSError），指令没有发出；需要马上平仓请在 Binance 页面上操作"
    assert outcome.command_op_id == "" and command_files(world) == []
    await world.close()


# ---------------------------------------------------------------- V13 (5)（TP4）：rescue_close_only 的中文


def test_frk_v13_5_rescue_close_only_gets_its_chinese_sentence_and_other_reasons_are_unchanged():
    assert common.ack_verdict({"status": "refused", "reason": "rescue_close_only"}) == (
        OperationStatus.REJECTED, CLOSE_ONLY)
    assert common.ack_verdict({"status": "refused", "reason": "dry_only"}) == (
        OperationStatus.REJECTED, "引擎拒绝了这条指令：dry_only")
    assert common.ack_verdict({"status": "failed", "reason": "rescue_close_only"}) == (
        OperationStatus.FAILED, "引擎没有执行成功：rescue_close_only")         # 只改「拒绝」这一种


async def test_frk_v13_5_a_switch_refused_by_the_channel_shows_the_sentence_and_keeps_the_code(world):
    rig = await dead_engine(world)
    world.start_fake({"switch_model": {"status": "refused", "reason": "rescue_close_only"}})

    outcome = await run_engine_command(world.deps, op_id="sw-tp4", kind="switch_model", operator="alice", model="m2")

    assert outcome.status is OperationStatus.REJECTED and outcome.result["message"] == CLOSE_ONLY
    assert outcome.result["reason"] == "rescue_close_only"           # 原因码原样留在结果里
    assert outcome.via == "engine" and rig.launches == []
    await world.close()


# ================================================================ 修补轮二 FR2-K（X1 §11 V14 (1)–(3)）
#
# 全部是追加的用例，上面的用例一个字没动。

MAYBE_WRITTEN = ("写指令时出错（OSError），详情见内核日志；查指令目录时也出错，指令可能已经写出，{doer}可能照常执行，"
                 "请到持仓页和 Binance 页面核对；请先看持仓再操作")


async def _rig_for(world, route: str) -> tuple[Rig, str]:
    """``engine``：引擎活着；``rescue``：引擎早就不在、通道就绪。返回 (Rig, 文字里的执行方)。"""
    if route == "engine":
        await world.begin(gate=Gate.RUNNING)
        return Rig(world, engine_alive=True), "引擎"
    rig = await dead_engine(world)
    rig.channel_up()
    return rig, "应急平仓通道"


async def _late_ack_alerts(world, cid: str) -> list[dict]:
    """之后回执到了：让监视做一次检查，返回「晚到的回执」告警。"""
    write_json(world.layout.acks / f"{cid}.json",
               {"op_id": cid, "kind": "partial_close", "status": "ok", "reason": None, "mode": "dry",
                "finished_ms": world.clock.now_ms(), "per_position": [entry("closed")], "warnings": []})
    await world.watch.tick()
    return world.alerts("engine_late_ack")


# ---------------------------------------------------------------- V14 (1)（FR-K-S1）：发指令、查找都抛 OSError


@pytest.mark.parametrize("route", ["engine", "rescue"])
async def test_fr2_1_an_os_error_on_send_and_on_the_lookup_is_unknown_not_not_sent(world, monkeypatch, route):
    rig, doer = await _rig_for(world, route)

    async def unwritable(**command: Any):
        raise OSError(5, "Input/output error")

    async def unreadable(**kwargs: Any):
        raise OSError(5, "Input/output error")
    world.commands.send = unwritable
    monkeypatch.setattr(world.facade, "pending_command", unreadable)

    outcome = await run_engine_command(world.deps, op_id="t-s1", kind="partial_close", operator="cli",
                                       symbol="EULUSDT", side="long", fraction=0.5)

    assert outcome.status is OperationStatus.UNKNOWN and outcome.ack_wait == "error"
    assert outcome.result["message"] == MAYBE_WRITTEN.format(doer=doer)       # 不是「指令没有发出」
    assert outcome.command_op_id == outcome.result["command_op_id"] == "t-s1"
    assert outcome.via == route and (("rescue" in outcome.result) == (route == "rescue"))
    assert rig.launches == []
    late = await _late_ack_alerts(world, "t-s1")                             # 指令其实写出了、回执晚到：有提醒
    assert len(late) == 1 and "t-s1" in late[0]["message"]
    await world.close()


async def test_fr2_1_the_lookup_reading_the_acks_raising_is_unknown_too(world, monkeypatch):
    """查找的第二步（读回执）出错：同样按「可能已经写出」记。"""
    await world.begin(gate=Gate.RUNNING)

    async def unwritable(**command: Any):
        raise OSError(28, "No space left on device")

    async def unreadable(cid: str):
        raise OSError(5, "Input/output error")
    world.commands.send = unwritable
    monkeypatch.setattr(world.commands, "read_ack", unreadable)

    outcome = await run_engine_command(world.deps, op_id="t-s1b", kind="close_one", operator="cli", symbol="EULUSDT",
                                       side="long")

    assert outcome.status is OperationStatus.UNKNOWN and outcome.ack_wait == "error"
    assert outcome.result["message"] == MAYBE_WRITTEN.format(doer="引擎")
    await world.close()


def test_fr2_1_the_module_docstring_says_where_bridge_is_imported():
    doc = common.__doc__
    assert "本层不导入 ``bridge``" not in doc
    assert "只有 ``_command_already_written`` 一处在用到时导入 ``bridge.command_op_id``" in doc


# ---------------------------------------------------------------- V14 (2)（FR-K-R4 / S2）：找到了文件也登记晚到的回执


@pytest.mark.parametrize("route", ["engine", "rescue"])
async def test_fr2_2_a_found_command_file_is_watched_for_a_late_ack(world, monkeypatch, route):
    rig, doer = await _rig_for(world, route)
    monkeypatch.setattr(writer_module, "os", ClosingFails())

    outcome = await run_engine_command(world.deps, op_id="t-s2", kind="partial_close", operator="cli",
                                       symbol="EULUSDT", side="long", fraction=0.5)
    monkeypatch.undo()

    assert outcome.status is OperationStatus.UNKNOWN and outcome.ack_wait == "error"
    assert outcome.result["message"] == (f"写指令时出错（OSError），详情见内核日志；指令已经写出，{doer}可能照常执行，"
                                         "请到持仓页和 Binance 页面核对；请先看持仓再操作")
    await world.watch.tick()
    assert world.alerts("engine_late_ack") == []                             # 还没有回执
    late = await _late_ack_alerts(world, "t-s2")
    assert len(late) == 1 and "t-s2" in late[0]["message"]
    assert late[0]["dedupe_key"] == "engine_late_ack:t-s2"
    await world.close()


async def test_fr2_2_a_failing_watch_registration_does_not_change_the_outcome(world, monkeypatch):
    await world.begin(gate=Gate.RUNNING)
    monkeypatch.setattr(writer_module, "os", ClosingFails())

    calls: list[tuple[str, str]] = []

    def broken(op_id: str, cid: str) -> None:
        calls.append((op_id, cid))                                # §11 V15 (3)（FR2-K-S1）：记下调用并断言
        raise RuntimeError("登记坏了")
    monkeypatch.setattr(world.watch, "note_timeout", broken)

    outcome = await run_engine_command(world.deps, op_id="t-s2b", kind="close_one", operator="cli", symbol="EULUSDT",
                                       side="long")

    assert outcome.status is OperationStatus.UNKNOWN and outcome.ack_wait == "error"
    assert outcome.command_op_id == "t-s2b"
    assert calls == [("t-s2b", "t-s2b")]
    await world.close()


# ---------------------------------------------------------------- V14 (3)（FR-K-S3）：只有「拒绝」才用表里的整句


async def test_fr2_3_a_channel_failed_with_rescue_close_only_still_says_the_rescue_channel(world):
    rig = await dead_engine(world)
    rig.channel_up()
    world.start_fake({"close_one": {"status": "failed", "reason": "rescue_close_only"}})

    outcome = await run_engine_command(world.deps, op_id="t-s3", kind="close_one", operator="cli", symbol="EULUSDT",
                                       side="long")

    assert outcome.status is OperationStatus.FAILED
    assert outcome.result["message"] == "应急平仓通道没有执行成功：rescue_close_only"
    assert "引擎" not in outcome.result["message"]
    assert outcome.via == "rescue" and outcome.result["reason"] == "rescue_close_only"
    await world.close()


async def test_fr2_3_a_channel_refusal_with_rescue_close_only_keeps_the_table_sentence(world):
    rig = await dead_engine(world)
    rig.channel_up()
    world.start_fake({"close_one": {"status": "refused", "reason": "rescue_close_only"}})

    outcome = await run_engine_command(world.deps, op_id="t-s3b", kind="close_one", operator="cli", symbol="EULUSDT",
                                       side="long")

    assert outcome.status is OperationStatus.REJECTED and outcome.result["message"] == CLOSE_ONLY
    assert outcome.via == "rescue"
    await world.close()


# ================================================================ 修补轮三 FR3-K（X1 §11 V15 (3)）
#
# 追加的用例；上面只在 V14 (2) 那条「登记出错」用例里加了记录调用、断言调用（V15 (3) 要求）。


async def test_fr3_3_command_op_id_itself_failing_is_unknown_without_a_number_and_without_a_watch(world, monkeypatch):
    """FR2-K-S1：发指令抛 OSError，查找时连操作号都换算不出来：结果未知、操作号是空的、不登记监视。"""
    import dmr_kernel.bridge as bridge_pkg

    await world.begin(gate=Gate.RUNNING)

    async def unwritable(**command: Any):
        raise OSError(5, "Input/output error")

    def no_number(op_id: str) -> str:
        raise ValueError("操作号换算不出来")
    world.commands.send = unwritable
    monkeypatch.setattr(bridge_pkg, "command_op_id", no_number)

    outcome = await run_engine_command(world.deps, op_id="t-s5", kind="close_one", operator="cli", symbol="EULUSDT",
                                       side="long")

    assert outcome.status is OperationStatus.UNKNOWN and outcome.ack_wait == "error"
    assert outcome.command_op_id == "" and outcome.result["command_op_id"] == ""
    assert outcome.result["message"] == MAYBE_WRITTEN.format(doer="引擎")     # 不是「指令没有发出」
    assert world.watch._timeouts == {}
    await world.close()


def test_fr3_3_the_outcome_docstring_says_an_unclear_lookup_still_carries_the_number():
    """FR2-K-R2（V15 认可）：``EngineOutcome`` 的说明补半句。"""
    doc = common.EngineOutcome.__doc__
    assert "指令没有写出去时是空字符串（没有这条指令）" in doc
    assert "写指令出错而查不清写没写出时，也填上换算出来的号" in doc

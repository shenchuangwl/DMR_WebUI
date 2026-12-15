"""应急平仓通道的内核一侧（P4 补充约定 X1 §3.2、§3.3 第 1–5、8 步，§11 V3、V5 (a)、V8、V9）：``bridge.rescue``。

都不起进程、不开端口：进程表、命令行是假的；启动命令一律是注入的假 ``run``（真的 ``real_systemctl_run`` 被
``tests/conftest.py`` 的夹具换掉，见文件末尾三道保险的用例）；时钟是 ``ManualClock``，``RescueChannel`` 的 ``sleep`` 是
「把时钟拨过去、再按剧本改一下世界」的假函数；桥接目录、引擎账本、通道状态文件都在 ``tmp_path``。
"""
from __future__ import annotations

import ast
import asyncio
import json
import os
import subprocess
from pathlib import Path
from typing import Any, Callable

import pytest

import dmr_kernel
from dmr_kernel.bridge import rescue
from dmr_kernel.bridge.rescue import (
    R1_TEXT, R2_TEXT, R3_TEXT, R4_TEXT, R5_TEXT, R6_TEXT, EngineBeat, RescueChannel, RescuePlan, beat_of, engine_state,
    read_rescue_status, recently_beat, rescue_phase, start_unit,
)
from dmr_kernel.core.clock import ManualClock
from dmr_kernel.ledger.engine_reader import EngineReader
from tests.unit.bridge.bridge_kit import T0, make_engine, write_json, write_pointer
from tests.unit.listsync.listsync_world import FakeNotifier

ENGINE_PID, RESCUE_PID = 4242, 6161
ENGINE_CMD = "/venv/bin/python -B bit/bit_multi_main.py --mode dry"
RESCUE_CMD = "/venv/bin/python -B bit/bit_multi_rescue.py"
UNIT = "dmr-engine-rescue.service"
STATUS_KEYS = ["schema", "pid", "started_ms", "heartbeat_ms", "loop_ms", "mode", "program", "state", "step", "reason",
               "exit_code", "engine_boot_id", "commands_done", "last_op_id", "unacked_ops", "idle_deadline_ms",
               "rss_kb"]
DETAIL_KEYS = {"unit", "launched", "launches", "engine_waited_ms", "start_waited_ms", "mode", "pid", "gate_closed",
               "problem"}


# ---------------------------------------------------------------- 假的世界


class Procs:
    """假进程表：活着的进程号和各自的命令行（``None`` = 读不到）。"""

    def __init__(self) -> None:
        self.alive: set[int] = set()
        self.cmdlines: dict[int, str | None] = {}

    def add(self, pid: int, cmdline: str | None) -> None:
        self.alive.add(pid)
        self.cmdlines[pid] = cmdline

    def kill(self, pid: int) -> None:
        self.alive.discard(pid)

    def pid_alive(self, pid: int) -> bool:
        return pid in self.alive

    def cmdline_of(self, pid: int) -> str | None:
        return self.cmdlines.get(pid) if pid in self.alive else None


def status_doc(now: int, *, state: str = "ready", pid: int = RESCUE_PID, heartbeat_ms: int | None = None,
               loop_ms: int | None = -1, reason: str | None = None, exit_code: int | None = None, mode: str = "dry",
               unacked_ops: list | None = None, step: str | None = None) -> dict:
    """通道状态文件（§2.7 的 17 个键）。``loop_ms=-1`` 表示「等于心跳」。"""
    hb = now if heartbeat_ms is None else heartbeat_ms
    return {"schema": 1, "pid": pid, "started_ms": hb - 10_000, "heartbeat_ms": hb,
            "loop_ms": hb if loop_ms == -1 else loop_ms, "mode": mode, "program": "short", "state": state,
            "step": step, "reason": reason, "exit_code": exit_code, "engine_boot_id": "boot-a", "commands_done": 0,
            "last_op_id": None, "unacked_ops": list(unacked_ops or []), "idle_deadline_ms": hb + 180_000,
            "rss_kb": 300_000}


class FakeRun:
    """注入的启动命令：记下每一次调用；``on_call`` 可以在被调时改世界（例如让通道过几秒就绪）。"""

    def __init__(self, *, returncode: int = 0, stdout: str = "", stderr: str = "",
                 on_call: Callable[[], None] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr
        self.on_call = on_call

    def __call__(self, argv, **kwargs):
        self.calls.append({"argv": list(argv), **kwargs})
        if self.on_call is not None:
            self.on_call()
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)


class FakeLedger:
    def __init__(self) -> None:
        self.audits: list[dict[str, Any]] = []

    async def write(self, fn, **kwargs):
        self.audits.append(kwargs)


class World:
    def __init__(self, tmp_path: Path, *, unit: str = UNIT, engine_alive: bool = False, started_ms: int = T0,
                 heartbeat_ms: int | None = None, now: int = T0 + 600_000, run: FakeRun | None = None) -> None:
        self.root = tmp_path / "bridge"
        self.clock = ManualClock(now)
        self.kit = make_engine(self.root, pid=ENGINE_PID, started_ms=started_ms,
                               heartbeat_ms=started_ms + 30_000 if heartbeat_ms is None else heartbeat_ms)
        self.reader = EngineReader(self.root, now_ms=self.clock.now_ms)
        self.procs = Procs()
        if engine_alive:
            self.procs.add(ENGINE_PID, ENGINE_CMD)
        self.ledger = FakeLedger()
        self.notifier = FakeNotifier()
        self.run = run if run is not None else FakeRun()
        self.ticks: list[Callable[[int], None]] = []    # 每次 sleep 之后按「现在」调一遍
        self.events: list[str] = []
        self.gate_calls = 0
        self.channel = RescueChannel(root=self.root, clock=self.clock, unit=unit, snapshot=self.snapshot,
                                     ledger=self.ledger, notifier=self.notifier, run=self.run,
                                     pid_alive=self.procs.pid_alive, cmdline_of=self.procs.cmdline_of,
                                     sleep=self.sleep)

    async def snapshot(self, max_age_ms: int = 1000):
        return await asyncio.to_thread(self.reader.snapshot)

    async def sleep(self, seconds: float) -> None:
        self.clock.advance(int(round(seconds * 1000)))
        now = self.clock.now_ms()
        for tick in list(self.ticks):
            tick(now)
        await asyncio.sleep(0)

    def now(self) -> int:
        return self.clock.now_ms()

    def status(self, **kwargs: Any) -> dict:
        doc = status_doc(self.now(), **kwargs)
        write_json(self.root / "rescue_current.json", doc)
        return doc

    def channel_up(self, *, state: str = "ready", **kwargs: Any) -> None:
        self.procs.add(RESCUE_PID, RESCUE_CMD)
        self.status(state=state, **kwargs)

    def ready_after(self, ms: int) -> Callable[[], None]:
        """给 ``FakeRun.on_call``：被调之后 ``ms`` 毫秒通道就绪（之后每次 sleep 都更新心跳）。"""
        def launched() -> None:
            due = self.now() + ms
            self.events.append("launch")

            def tick(now: int) -> None:
                if now >= due:
                    self.channel_up()
            self.ticks.append(tick)
        return launched

    async def on_dead(self) -> bool:
        self.gate_calls += 1
        self.events.append("gate")
        return True

    async def prepare(self, op_id: str = "op-1") -> RescuePlan:
        return await self.channel.prepare(op_id=op_id, operator="alice", on_dead=self.on_dead)

    def close(self) -> None:
        self.kit.close()


@pytest.fixture
def make(tmp_path):
    made: list[World] = []

    def factory(**kwargs: Any) -> World:
        world = World(tmp_path, **kwargs)
        made.append(world)
        return world

    yield factory
    for world in made:
        world.close()


def state_of(world: World, beat: EngineBeat | None = None) -> str:
    snap = world.reader.snapshot()
    return engine_state(world.root, beat if beat is not None else beat_of(snap), world.now(),
                        pid_alive=world.procs.pid_alive, cmdline_of=world.procs.cmdline_of)


# ================================================================ engine_state


def test_engine_alive_when_the_process_runs_and_the_heartbeat_moved_past_the_start(make):
    world = make(engine_alive=True)
    assert state_of(world) == "alive"


def test_engine_starting_when_the_heartbeat_still_equals_the_start(make):
    world = make(engine_alive=True, started_ms=T0 + 590_000, heartbeat_ms=T0 + 590_000)
    assert state_of(world) == "starting"


def test_engine_started_over_two_minutes_ago_without_a_heartbeat_counts_as_alive(make):
    world = make(engine_alive=True, started_ms=T0 + 600_000 - 120_001, heartbeat_ms=T0 + 600_000 - 120_001)
    assert state_of(world) == "alive"
    world2_beat = beat_of(world.reader.snapshot())
    assert world2_beat.heartbeat_ms == world2_beat.started_ms


def test_engine_with_an_unreadable_ledger_but_a_running_process_is_alive(make):
    world = make(engine_alive=True)
    assert state_of(world, rescue.UNAVAILABLE_BEAT) == "alive"


def test_engine_process_gone_is_dead_even_with_a_fresh_heartbeat(make):
    world = make(engine_alive=False, heartbeat_ms=T0 + 599_000)
    assert state_of(world) == "dead"


def test_engine_pid_taken_by_another_program_is_dead(make):
    world = make()
    world.procs.add(ENGINE_PID, "/usr/bin/vim notes.txt")
    assert state_of(world) == "dead"


def test_engine_with_an_unreadable_command_line_follows_the_heartbeat(make):
    world = make(heartbeat_ms=T0 + 600_000 - 60_000)
    world.procs.add(ENGINE_PID, None)
    assert state_of(world) == "alive"
    world.clock.advance(1)
    assert state_of(world) == "dead"


def test_engine_without_a_pointer_is_unknown(make):
    world = make(engine_alive=True)
    os.unlink(world.root / "engine_current.json")
    assert state_of(world) == "unknown"


def test_engine_state_treats_a_snapshot_of_another_boot_as_unavailable(make):
    """§11 V3 (a)：快照的启动编号和指向文件不一致（还没重读到）→ 按快照不可用判：进程在、命令行是引擎 → alive。"""
    world = make(engine_alive=True, started_ms=T0 + 590_000, heartbeat_ms=T0 + 590_000)
    beat = beat_of(world.reader.snapshot())
    assert beat.boot_id == "boot-a" and state_of(world, beat) == "starting"
    write_pointer(world.root, boot_id="boot-b", pid=ENGINE_PID, started_ms=T0 + 595_000)
    assert state_of(world, beat) == "alive"


def test_recently_beat_is_strictly_within_45_seconds():
    beat = EngineBeat(True, T0, T0 + 1000)
    assert recently_beat(beat, T0 + 1000 + 44_999) is True
    assert recently_beat(beat, T0 + 1000 + 45_000) is False
    assert recently_beat(rescue.UNAVAILABLE_BEAT, T0) is False


# ================================================================ rescue_phase


def phase_of(world: World) -> str:
    return rescue_phase(read_rescue_status(world.root), world.now(), pid_alive=world.procs.pid_alive,
                        cmdline_of=world.procs.cmdline_of)


@pytest.mark.parametrize("state, expected", [("starting", "starting"), ("ready", "ready"), ("busy", "ready")])
def test_three_running_states(make, state, expected):
    world = make()
    world.channel_up(state=state)
    assert phase_of(world) == expected


def test_a_stale_heartbeat_means_no_channel(make):
    world = make()
    world.channel_up(heartbeat_ms=T0 + 600_000 - 20_001)
    assert phase_of(world) == "none"
    world.status(heartbeat_ms=T0 + 600_000 - 20_000, loop_ms=T0 + 600_000 - 20_000)
    assert phase_of(world) == "ready"


def test_a_dead_process_or_a_foreign_command_line_means_no_channel(make):
    world = make()
    world.channel_up()
    world.procs.kill(RESCUE_PID)
    assert phase_of(world) == "none"
    world.procs.add(RESCUE_PID, ENGINE_CMD)
    assert phase_of(world) == "none"
    world.procs.add(RESCUE_PID, None)                       # 读不到命令行：只看状态、心跳、进程
    assert phase_of(world) == "ready"


@pytest.mark.parametrize("state", ["exited", "failed"])
def test_finished_channels_are_not_running(make, state):
    world = make()
    world.channel_up(state=state, reason="idle", exit_code=0)
    assert phase_of(world) == "none"


def test_a_broken_status_file_reads_as_none(make):
    world = make()
    world.procs.add(RESCUE_PID, RESCUE_CMD)
    (world.root / "rescue_current.json").write_text("{not json", encoding="utf-8")
    assert read_rescue_status(world.root) is None and phase_of(world) == "none"
    write_json(world.root / "rescue_current.json", {**status_doc(world.now()), "schema": 2})
    assert read_rescue_status(world.root) is None
    write_json(world.root / "rescue_current.json", [1, 2])
    assert read_rescue_status(world.root) is None


def test_ready_with_an_old_loop_is_stuck_and_a_null_loop_is_not(make):
    world = make()
    world.channel_up(loop_ms=T0 + 600_000 - 30_001)
    assert phase_of(world) == "stuck"
    world.status(loop_ms=T0 + 600_000 - 30_000)
    assert phase_of(world) == "ready"
    world.status(loop_ms=None)                                # V8：旧通道没有 loop_ms，不判卡住
    assert phase_of(world) == "ready"


def test_busy_for_more_than_300_seconds_is_stuck(make):
    """§11 V5 (a)。"""
    world = make()
    world.channel_up(state="busy", loop_ms=T0 + 600_000 - 300_001)
    assert phase_of(world) == "stuck"
    world.status(state="busy", loop_ms=T0 + 600_000 - 300_000)
    assert phase_of(world) == "ready"
    world.status(state="busy", loop_ms=None)
    assert phase_of(world) == "ready"


# ================================================================ 启动命令


def test_the_start_command_is_exactly_five_words_with_three_environment_keys(monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")
    monkeypatch.setenv("DMR_SOMETHING_ELSE", "must-not-pass")
    monkeypatch.setattr(rescue, "find_systemctl", lambda: "/usr/bin/systemctl")
    run = FakeRun(stdout="")

    assert start_unit(UNIT, run) == (True, "")
    assert len(run.calls) == 1
    call = run.calls[0]
    assert call["argv"] == ["/usr/bin/systemctl", "--user", "start", "--no-block", UNIT]
    assert call["env"] == {"PATH": "/usr/bin:/bin", "XDG_RUNTIME_DIR": "/run/user/1000",
                           "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus"}
    assert call["timeout"] == 10.0
    assert set(call) == {"argv", "env", "timeout"}            # 没有 shell 之类的别的参数


def test_without_a_session_bus_only_two_keys_and_the_runtime_dir_falls_back(monkeypatch):
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    monkeypatch.setattr(rescue, "find_systemctl", lambda: "/usr/bin/systemctl")
    run = FakeRun()
    start_unit(UNIT, run)
    assert run.calls[0]["env"] == {"PATH": "/usr/bin:/bin", "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"}


def test_the_real_function_passes_shell_false_to_subprocess(monkeypatch, _no_real_systemctl):
    """第二道保险之外的形状：把 ``subprocess.run`` 换成记录器、去掉测试环境标志，再调原来的函数。"""
    seen: list[tuple] = []

    def recorder(argv, **kwargs):
        seen.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(rescue.subprocess, "run", recorder)
    monkeypatch.delenv("DMR_WEBUI_NO_NETWORK", raising=False)
    monkeypatch.delenv("DMR_WEBUI_E2E", raising=False)
    _no_real_systemctl(["/usr/bin/systemctl", "--user", "start", "--no-block", UNIT], env={"PATH": "/usr/bin:/bin"},
                       timeout=10.0)
    assert len(seen) == 1
    argv, kwargs = seen[0]
    assert argv == ["/usr/bin/systemctl", "--user", "start", "--no-block", UNIT]
    assert kwargs["shell"] is False and kwargs["env"] == {"PATH": "/usr/bin:/bin"} and kwargs["timeout"] == 10.0


def test_manual_never_runs_anything(make):
    run = FakeRun()
    assert start_unit("manual", run)[0] is False and run.calls == []
    world = make(unit="manual")
    world.clock.advance(60_000)                               # 引擎早就不在了

    plan = asyncio.run(world.prepare())

    assert (plan.via, plan.ok, plan.message) == ("rescue", False, R3_TEXT)
    assert plan.detail["problem"] == "manual" and world.run.calls == []
    assert world.gate_calls == 1
    assert world.notifier.alerts == []                        # R3 不发告警（§3.9 只列 R1、R2、R4、R5、R6）


def test_a_unit_name_without_rescue_is_never_started():
    run = FakeRun()
    assert start_unit("dmr-engine.service", run) == (False, "单元名不合格，没有执行启动命令")
    assert run.calls == []


def test_a_missing_systemctl_is_a_start_failure(monkeypatch):
    monkeypatch.setattr(rescue.shutil, "which", lambda *a, **k: None)
    run = FakeRun()
    assert start_unit(UNIT, run) == (False, "找不到 systemctl") and run.calls == []


# ================================================================ prepare（§3.3 第 1–5 步）


async def test_a_ready_channel_is_used_directly(make):
    world = make()
    world.channel_up(mode="dry")

    plan = await world.prepare()

    assert (plan.via, plan.ok, plan.message) == ("rescue", True, "")
    assert set(plan.detail) == DETAIL_KEYS
    assert plan.detail == {"unit": UNIT, "launched": False, "launches": 0, "engine_waited_ms": 0,
                           "start_waited_ms": 0, "mode": "dry", "pid": RESCUE_PID, "gate_closed": True,
                           "problem": None}
    assert world.run.calls == [] and world.gate_calls == 1


async def test_a_stuck_channel_gives_r5_and_no_launch(make):
    world = make()
    world.channel_up(loop_ms=T0 + 600_000 - 60_000)

    plan = await world.prepare()

    assert (plan.via, plan.ok, plan.message) == ("rescue", False, R5_TEXT)
    assert plan.detail["problem"] == "stuck" and world.run.calls == []
    assert [a["kind"] for a in world.notifier.alerts] == ["engine_rescue_failed"]
    assert world.notifier.alerts[0]["message"] == R5_TEXT


async def test_an_alive_engine_goes_the_old_way_without_touching_the_gate(make):
    world = make(engine_alive=True)
    plan = await world.prepare()
    assert (plan.via, plan.ok) == ("engine", True)
    assert world.gate_calls == 0 and world.run.calls == [] and world.clock.now_ms() == T0 + 600_000


async def test_an_unknown_engine_goes_the_old_way(make):
    world = make()
    os.unlink(world.root / "engine_current.json")
    plan = await world.prepare()
    assert plan.via == "engine" and world.gate_calls == 0 and world.run.calls == []


async def test_a_just_died_engine_that_comes_back_after_20_seconds_runs_it_itself(make):
    world = make(heartbeat_ms=T0 + 600_000 - 2_000)            # 进程不在、心跳 2 秒前：刚死
    began = world.now()

    def restart(now: int) -> None:
        if now - began >= 20_000 and ENGINE_PID not in world.procs.alive:
            world.kit.start(boot_id="boot-b", pid=ENGINE_PID, started_ms=now - 15_000, heartbeat_ms=now - 2_000)
            write_pointer(world.root, boot_id="boot-b", pid=ENGINE_PID, started_ms=now - 15_000)
            world.procs.add(ENGINE_PID, ENGINE_CMD)
    world.ticks.append(restart)

    plan = await world.prepare()

    assert (plan.via, plan.ok) == ("engine", True)
    assert world.run.calls == []                              # 一次启动命令都没发
    assert world.gate_calls == 1 and world.events == ["gate"]   # 闸已关（在等引擎之前）
    assert plan.detail["engine_waited_ms"] == 20_000


async def test_a_flapping_engine_is_waited_for_45_seconds_then_the_channel_is_started(make):
    """假进程表「每 10 秒活 3 秒，心跳始终等于启动时刻」：一直是启动中 / 刚死，等满 45 秒后启动通道。"""
    world = make(heartbeat_ms=T0 + 600_000 - 1_000, started_ms=T0 + 600_000 - 1_000)
    began = world.now()
    states: list[str] = []

    def flap(now: int) -> None:
        if "launch" in world.events:
            world.procs.kill(ENGINE_PID)
            return
        if (now - began) % 10_000 < 3_000:
            if ENGINE_PID not in world.procs.alive:
                world.kit.start(boot_id=f"boot-{now}", pid=ENGINE_PID, started_ms=now, heartbeat_ms=now)
                write_pointer(world.root, boot_id=f"boot-{now}", pid=ENGINE_PID, started_ms=now)
                world.procs.add(ENGINE_PID, ENGINE_CMD)
        else:
            world.procs.kill(ENGINE_PID)
        states.append(state_of(world))
    world.ticks.append(flap)
    world.run.on_call = world.ready_after(3_000)

    plan = await world.prepare()

    assert "alive" not in states and {"starting", "dead"} <= set(states)
    assert world.events[:2] == ["gate", "launch"]             # 关闸在启动之前
    assert len(world.run.calls) == 1
    assert plan.detail["engine_waited_ms"] == 45_000
    assert (plan.via, plan.ok) == ("rescue", True)            # 全程没有一次交给引擎
    assert plan.detail["launched"] is True and plan.detail["launches"] == 1


async def test_after_a_launch_the_channel_is_ready_on_the_third_second(make):
    world = make()
    world.clock.advance(60_000)                               # 心跳早就旧了：不是刚死
    world.run.on_call = world.ready_after(3_000)

    plan = await world.prepare("op-7")

    assert (plan.via, plan.ok) == ("rescue", True)
    assert plan.detail == {"unit": UNIT, "launched": True, "launches": 1, "engine_waited_ms": 0,
                           "start_waited_ms": 3_000, "mode": "dry", "pid": RESCUE_PID, "gate_closed": True,
                           "problem": None}
    assert world.events == ["gate", "launch"]
    assert world.ledger.audits == [{"at_ms": T0 + 660_000, "operator": "alice", "action": "rescue.start",
                                    "target": UNIT, "before": None,
                                    "after": {"op_id": "op-7", "exit_code": 0, "attempt": 1}}]
    alert = world.notifier.alerts[0]
    assert (alert["kind"], alert["message"], alert["dedupe_key"]) == (
        "engine_rescue_started", "引擎没在运行，已为操作 op-7（alice）启动应急平仓通道", "engine_rescue_started:op-7")


async def test_a_failing_start_command_gives_r1_with_its_first_line(make):
    world = make(run=FakeRun(returncode=5, stderr="\nFailed to start dmr-engine-rescue.service: Unit not found.\nmore"))
    world.clock.advance(60_000)

    plan = await world.prepare()

    expected = R1_TEXT.format(line="Failed to start dmr-engine-rescue.service: Unit not found.")
    assert plan.message == expected
    assert expected == ("引擎没在运行，应急平仓通道启动失败（Failed to start dmr-engine-rescue.service: Unit not found.），"
                        "指令没有发出。请联系项目总开发师；需要马上平仓请在 Binance 页面上操作")
    assert (plan.via, plan.ok, plan.detail["problem"]) == ("rescue", False, "launch_failed")
    assert world.ledger.audits[0]["after"] == {"op_id": "op-1", "exit_code": 5, "attempt": 1}
    assert [a["kind"] for a in world.notifier.alerts] == ["engine_rescue_failed"]


async def test_a_channel_that_never_gets_ready_gives_r2_after_90_seconds_and_relaunches_once(make):
    world = make()
    world.clock.advance(60_000)
    times: list[int] = []
    world.run.on_call = lambda: times.append(world.now())

    plan = await world.prepare()

    start = T0 + 660_000
    assert times == [start, start + 45_000]                   # 44 秒内不重发；满 45 秒再发一次；不发第三次
    assert plan.message == R2_TEXT.format(seconds="90", last="没有看到通道的状态文件")
    assert plan.message == ("引擎没在运行，应急平仓通道 90 秒内没有就绪（没有看到通道的状态文件），指令没有发出。"
                            "请稍后重试或联系项目总开发师；需要马上平仓请在 Binance 页面上操作")
    assert plan.detail["problem"] == "not_ready" and plan.detail["launches"] == 2
    assert plan.detail["start_waited_ms"] == 90_000


async def test_a_channel_seen_starting_is_not_relaunched_and_r2_shows_its_last_state(make):
    world = make()
    world.clock.advance(60_000)

    def starting() -> None:
        def tick(now: int) -> None:
            world.channel_up(state="starting", step="lock")
        world.ticks.append(tick)
    world.run.on_call = starting

    plan = await world.prepare()

    assert len(world.run.calls) == 1
    assert plan.message == R2_TEXT.format(seconds="90", last="状态 starting / lock")


@pytest.mark.parametrize("reason, exit_code, chinese", [
    ("exchange_unreachable", 1, "连不上交易所"),
    ("lock_file_error", 1, "引擎的进程锁文件或它所在的目录打不开，通道没有起来"),
    ("interrupted", 130, "通道在准备就绪之前被要求停止，没有起来"),
    ("something_new", 1, "something_new"),
])
async def test_a_channel_that_reports_a_failure_gives_r4_at_once(make, reason, exit_code, chinese):
    world = make()
    world.clock.advance(60_000)

    def fails() -> None:
        world.status(state="failed", reason=reason, exit_code=exit_code)
    world.run.on_call = fails

    plan = await world.prepare()

    assert plan.message == R4_TEXT.format(reason=chinese)
    assert plan.message == f"引擎没在运行，应急平仓通道启动后退出：{chinese}，指令没有发出。需要马上平仓请在 Binance 页面上操作"
    assert plan.detail["problem"] == f"channel_failed:{reason}"
    assert world.now() == T0 + 661_000                        # 不再等
    assert len(world.run.calls) == 1


async def test_an_old_failure_from_before_the_launch_is_ignored(make):
    world = make()
    world.clock.advance(60_000)
    world.status(state="failed", reason="exchange_unreachable", exit_code=1, heartbeat_ms=T0 + 650_000)
    world.run.on_call = world.ready_after(2_000)
    plan = await world.prepare()
    assert (plan.via, plan.ok) == ("rescue", True)


async def test_lock_busy_then_an_alive_engine_hands_it_to_the_engine(make):
    world = make()
    world.clock.advance(60_000)

    def busy() -> None:
        world.status(state="failed", reason="lock_busy", exit_code=3)
        due = world.now() + 3_000

        def tick(now: int) -> None:
            if now >= due and ENGINE_PID not in world.procs.alive:
                world.kit.start(boot_id="boot-c", pid=ENGINE_PID, started_ms=now - 20_000, heartbeat_ms=now - 5_000)
                write_pointer(world.root, boot_id="boot-c", pid=ENGINE_PID, started_ms=now - 20_000)
                world.procs.add(ENGINE_PID, ENGINE_CMD)
        world.ticks.append(tick)
    world.run.on_call = busy

    plan = await world.prepare()
    assert (plan.via, plan.ok) == ("engine", True)


async def test_lock_busy_with_an_engine_that_never_gets_alive_gives_r6(make):
    world = make()
    world.clock.advance(60_000)
    world.run.on_call = lambda: world.status(state="failed", reason="lock_busy", exit_code=3)

    plan = await world.prepare()

    assert plan.message == R6_TEXT
    assert plan.message == ("引擎进程占着锁，但还没有开始执行指令（正在启动或卡住），应急平仓通道拿不到锁，指令没有发出。"
                            "请一两分钟后重试；一直这样请联系项目总开发师，需要马上平仓请在 Binance 页面上操作")
    assert plan.detail["problem"] == "channel_failed:lock_busy"
    assert world.now() == T0 + 660_000 + 1_000 + 5_000


async def test_two_concurrent_prepares_start_the_unit_only_once(make):
    world = make()
    world.clock.advance(60_000)
    world.run.on_call = world.ready_after(3_000)

    first, second = await asyncio.gather(world.prepare("op-a"), world.prepare("op-b"))

    assert len(world.run.calls) == 1
    assert (first.via, first.ok, second.via, second.ok) == ("rescue", True, "rescue", True)
    assert first.detail["launched"] is True and second.detail["launched"] is False


async def test_a_raising_on_dead_does_not_stop_the_rest(make):
    world = make()
    world.clock.advance(60_000)
    world.run.on_call = world.ready_after(1_000)

    async def broken() -> bool:
        raise RuntimeError("闸关不上")

    plan = await world.channel.prepare(op_id="op-x", operator="alice", on_dead=broken)

    assert (plan.via, plan.ok) == ("rescue", True)
    assert plan.detail["gate_closed"] is False and len(world.run.calls) == 1


# ================================================================ wait_ack（§3.3 第 8 步，§11 V3 (b)）


class FakeCommands:
    """``commands.wait_ack`` 的替身：每次调用把时钟拨过 ``wait_s``（真实时间只睡一点点）；``ack_when(now)`` 为真时给回执。"""

    def __init__(self, world: World, ack_when: Callable[[int], dict | None]) -> None:
        self.world = world
        self.ack_when = ack_when
        self.calls = 0

    async def wait_ack(self, cid: str, *, wait_s: float) -> dict | None:
        self.calls += 1
        ack = self.ack_when(self.world.now())
        if ack is not None:
            return ack
        await asyncio.sleep(min(wait_s, 0.02))
        await self.world.sleep(wait_s)
        return self.ack_when(self.world.now())


ACK = {"op_id": "op-1", "kind": "close_one", "status": "ok", "reason": None, "per_position": [], "warnings": [],
       "finished_ms": 0, "mode": "dry"}


async def test_a_channel_that_vanishes_while_waiting_is_started_once_more_and_its_ack_is_used(make):
    world = make()
    world.clock.advance(60_000)
    world.channel_up()
    plan = await world.prepare()
    assert plan.ok and world.run.calls == []
    world.procs.kill(RESCUE_PID)                              # 通道没了
    world.status(state="exited", reason="signal", exit_code=0)
    world.run.on_call = world.ready_after(2_000)
    commands = FakeCommands(world, lambda now: dict(ACK) if world.run.calls and RESCUE_PID in world.procs.alive else None)

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=2.0, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead)

    assert ack == ACK and final.via == "rescue"
    assert len(world.run.calls) == 1 and final.detail["launches"] == 1 and final.detail["launched"] is True


async def test_an_engine_that_dies_while_waiting_hands_over_to_the_channel(make):
    world = make(engine_alive=True)
    plan = await world.prepare()
    assert plan.via == "engine"
    world.procs.kill(ENGINE_PID)
    world.clock.advance(60_000)                               # 不是刚死：直接起通道
    world.run.on_call = world.ready_after(3_000)
    commands = FakeCommands(world, lambda now: dict(ACK) if RESCUE_PID in world.procs.alive else None)

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=1.0, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead, expires_ms=world.now() + 200_000)

    assert ack == ACK and final.via == "rescue" and final.ok
    assert world.events == ["gate", "launch"] and len(world.run.calls) == 1


async def test_an_engine_that_dies_after_the_command_expired_is_not_followed_by_a_launch(make):
    """§11 V11 (1)（改 V3 (b)）：指令已经过期就不再启动通道；内核断定不了引擎死前执行没执行，所以是「可能已经执行了一部分」。"""
    world = make(engine_alive=True)
    plan = await world.prepare()
    world.procs.kill(ENGINE_PID)
    world.clock.advance(60_000)
    commands = FakeCommands(world, lambda now: None)

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=1.0, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead, expires_ms=world.now() - 1)

    assert ack is None
    assert (final.via, final.ok, final.message) == (
        "rescue", False, "指令已经过期；引擎在等回执期间停止，这条指令可能已经执行了一部分：请到持仓页和 Binance 页面核对")
    assert final.detail["problem"] == "command_expired"
    assert world.run.calls == [] and world.gate_calls == 1
    assert world.notifier.alerts == []                        # 不发 engine_rescue_failed


async def test_a_timeout_with_the_command_in_unacked_ops_is_marked(make):
    world = make()
    world.clock.advance(60_000)
    world.channel_up()
    plan = await world.prepare()

    def tick(now: int) -> None:
        world.status(unacked_ops=["op-1"])
    world.ticks.append(tick)
    commands = FakeCommands(world, lambda now: None)

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=0.3, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead)

    assert ack is None and final.detail["problem"] == "ack_unwritten"


# ================================================================ blocking、view


async def test_blocking_while_the_channel_runs(make):
    world = make()
    assert await world.channel.blocking() is None
    for state, loop in (("starting", -1), ("ready", -1), ("ready", T0 + 500_000)):
        world.channel_up(state=state, loop_ms=loop)
        assert await world.channel.blocking() == "应急平仓通道正在运行"
    world.status(state="exited", reason="idle", exit_code=0)
    assert await world.channel.blocking() is None


# ================================================================ 结构：全内核只有这个文件导入 subprocess


def test_only_this_module_imports_subprocess_in_the_kernel():
    root = Path(dmr_kernel.__file__).resolve().parent
    found: list[str] = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            if any(name == "subprocess" or name.startswith("subprocess.") for name in names):
                found.append(path.relative_to(root).as_posix())
    assert found == ["bridge/rescue.py"]


# ================================================================ 测试里执行不了真的启动命令：三道保险各一条


def test_safeguard_1_the_channel_has_no_default_run(tmp_path):
    with pytest.raises(TypeError):
        RescueChannel(root=tmp_path, clock=ManualClock(T0), unit=UNIT, snapshot=None, ledger=None,  # type: ignore[call-arg]
                      notifier=None)


def test_safeguard_2_the_real_function_refuses_in_the_test_environment(monkeypatch, _no_real_systemctl):
    called: list[tuple] = []

    def must_not_run(*args, **kwargs):
        called.append((args, kwargs))
        raise AssertionError("subprocess.run 被调到了")

    monkeypatch.setattr(rescue.subprocess, "run", must_not_run)
    assert os.environ.get("DMR_WEBUI_NO_NETWORK") == "1" or os.environ.get("DMR_WEBUI_E2E") == "1"
    with pytest.raises(RuntimeError, match="测试环境里不许执行 systemctl"):
        _no_real_systemctl(["/usr/bin/systemctl", "--user", "start", "--no-block", UNIT],
                           env={"PATH": "/usr/bin:/bin"}, timeout=10.0)
    assert called == []


def test_safeguard_3_the_module_function_is_replaced_by_one_that_fails_the_test(_no_real_systemctl, monkeypatch):
    replaced = rescue.real_systemctl_run
    assert replaced is not _no_real_systemctl
    monkeypatch.setattr(rescue.subprocess, "run", lambda *a, **k: pytest.fail("subprocess.run 被调到了"))
    with pytest.raises(pytest.fail.Exception, match="测试走到了真的 real_systemctl_run"):
        rescue.real_systemctl_run(["/usr/bin/systemctl", "--user", "start", "--no-block", UNIT],
                                  env={"PATH": "/usr/bin:/bin"}, timeout=10.0)
    replaced.calls.clear()   # 这一条是故意调的：清掉记录，免得夹具收尾时再判失败


def test_the_status_keys_match_section_2_7():
    assert list(status_doc(T0)) == STATUS_KEYS and len(STATUS_KEYS) == 17
    assert json.loads(json.dumps(status_doc(T0)))["schema"] == 1


# ================================================================ X1k-2（X1 §11 V11）


EXPIRED_ENGINE = "指令已经过期；引擎在等回执期间停止，这条指令可能已经执行了一部分：请到持仓页和 Binance 页面核对"
EXPIRED_CHANNEL = "指令已经过期；应急平仓通道在等回执期间退出，这条指令可能已经执行了一部分：请到持仓页和 Binance 页面核对"


class LoopCommands:
    """``commands.wait_ack`` 的替身，按事件循环的真实时间走（不拨假时钟）：``ack_when(loop_now)`` 为真时给回执。

    用来核对「等回执的终点」这类按真实时间算的东西（V11 (2)）。"""

    def __init__(self, ack_when: Callable[[float], dict | None]) -> None:
        self.ack_when = ack_when
        self.calls: list[float] = []

    async def wait_ack(self, cid: str, *, wait_s: float) -> dict | None:
        loop = asyncio.get_running_loop()
        self.calls.append(wait_s)
        end = loop.time() + max(wait_s, 0.0)
        while True:
            ack = self.ack_when(loop.time())
            if ack is not None or loop.time() >= end:
                return ack
            await asyncio.sleep(min(0.01, max(end - loop.time(), 0.0)))


def slow_sleeps(world: World, real_s: float) -> None:
    """让 ``RescueChannel`` 的每一次 ``sleep`` 另外花 ``real_s`` 秒真实时间（启动通道因此要花真实时间）。"""
    fake_sleep = world.sleep

    async def sleep(seconds: float) -> None:
        await fake_sleep(seconds)
        await asyncio.sleep(real_s)
    world.channel._sleep = sleep


# ---------------------------------------------------------------- V11 (1)：走通道时通道退出、指令已过期


async def test_v11_1_a_channel_that_exits_after_the_command_expired_is_not_relaunched(make):
    world = make()
    world.clock.advance(60_000)
    world.channel_up()
    plan = await world.prepare()
    assert (plan.via, plan.ok) == ("rescue", True)
    world.procs.kill(RESCUE_PID)                              # 通道在等回执期间退出
    world.status(state="exited", reason="signal", exit_code=0)
    commands = FakeCommands(world, lambda now: None)

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=1.0, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead, expires_ms=world.now() - 1)

    assert ack is None
    assert (final.via, final.ok, final.message) == ("rescue", False, EXPIRED_CHANNEL)
    assert final.detail["problem"] == "command_expired"
    assert world.run.calls == [] and world.ledger.audits == []   # 没有再启动通道
    assert world.notifier.alerts == []


async def test_v11_1_an_expired_command_listed_in_unacked_ops_keeps_the_unwritten_ack_sentence(make):
    """通道退出时把这条指令列进了 ``unacked_ops``（执行了、回执没写出来）：这一句比「可能执行了一部分」更准，照它记。"""
    world = make()
    world.clock.advance(60_000)
    world.channel_up()
    plan = await world.prepare()
    world.procs.kill(RESCUE_PID)
    world.status(state="exited", reason="signal", exit_code=0, unacked_ops=["op-1"])
    commands = FakeCommands(world, lambda now: None)

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=1.0, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead, expires_ms=world.now() - 1)

    assert ack is None and final.detail["problem"] == "ack_unwritten" and final.via == "rescue"
    assert world.run.calls == []


async def test_v11_1_an_ack_that_arrives_just_as_the_command_expires_is_still_used(make):
    """判过期之前最后看一眼回执：回执已经到了就照回执记。"""
    world = make()
    world.clock.advance(60_000)
    world.channel_up()
    plan = await world.prepare()
    world.procs.kill(RESCUE_PID)
    world.status(state="exited", reason="idle", exit_code=0)
    calls: list[int] = []

    def ack_when(now: int) -> dict | None:
        calls.append(now)
        return dict(ACK) if len(calls) >= 3 else None              # 第二次调用（切片）之后、判过期时那一眼看到
    commands = FakeCommands(world, ack_when)

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=1.0, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead, expires_ms=world.now() - 1)

    assert ack == ACK and final.via == "rescue" and final.ok
    assert world.run.calls == []


# ---------------------------------------------------------------- V11 (2)：再启动之后的等待


async def test_v11_2_after_relaunching_the_channel_the_wait_runs_until_ready_plus_wait_s(make, monkeypatch):
    monkeypatch.setattr(rescue, "RESCUE_ACK_SLICE_S", 0.02)
    world = make()
    world.clock.advance(60_000)
    world.channel_up()
    plan = await world.prepare()
    world.procs.kill(RESCUE_PID)
    world.status(state="exited", reason="signal", exit_code=0)
    world.run.on_call = world.ready_after(3_000)
    # §11 V12 (6)（X1k-2-R7）：真实时间的余量放宽（wait_s 1.0、回执延迟 0.3、慢睡 0.4），内存紧、别的测试同时跑也不抖
    slow_sleeps(world, 0.4)                                   # 起通道花 3 次 sleep ≈ 1.2 秒真实时间，超过原来的 1.0 秒
    loop = asyncio.get_running_loop()
    ready_at: list[float] = []

    def ack_when(loop_now: float) -> dict | None:
        if RESCUE_PID in world.procs.alive and not ready_at:
            ready_at.append(loop_now)
        return dict(ACK) if ready_at and loop_now >= ready_at[0] + 0.3 else None
    commands = LoopCommands(ack_when)
    began = loop.time()

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=1.0, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead, expires_ms=world.now() + 200_000)

    assert ready_at and ready_at[0] - began > 1.0               # 通道就绪时原来的终点已经过了
    assert ack == ACK and (final.via, final.ok) == ("rescue", True)
    assert len(world.run.calls) == 1 and final.detail["launches"] == 1


async def test_v11_2_a_relaunch_that_finds_the_engine_back_switches_the_plan_to_the_engine(make):
    world = make()
    world.clock.advance(60_000)
    world.channel_up()
    plan = await world.prepare()
    world.procs.kill(RESCUE_PID)
    world.status(state="exited", reason="signal", exit_code=0)

    def engine_back() -> None:
        world.kit.start(boot_id="boot-r", pid=ENGINE_PID, started_ms=world.now() - 20_000, heartbeat_ms=world.now())
        write_pointer(world.root, boot_id="boot-r", pid=ENGINE_PID, started_ms=world.now() - 20_000)
        world.procs.add(ENGINE_PID, ENGINE_CMD)
    world.run.on_call = engine_back
    commands = FakeCommands(world, lambda now: dict(ACK) if ENGINE_PID in world.procs.alive else None)

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=1.0, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead, expires_ms=world.now() + 200_000)

    assert ack == ACK and final.via == "engine"               # 再启动之后用新计划的路
    assert len(world.run.calls) == 1


async def test_v11_2_a_timeout_after_an_extended_wait_reports_the_seconds_actually_waited(make, monkeypatch):
    """引擎在等回执期间死了、起了通道（假时钟上花 3 秒）、通道一直不回：``waited_s`` 是实际等了的秒数。"""
    monkeypatch.setattr(rescue, "RESCUE_ACK_SLICE_S", 0.02)
    world = make(engine_alive=True)
    plan = await world.prepare()
    world.procs.kill(ENGINE_PID)
    world.clock.advance(60_000)
    world.run.on_call = world.ready_after(3_000)
    commands = LoopCommands(lambda loop_now: None)

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=0.2, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead, expires_ms=world.now() + 200_000)

    assert ack is None and (final.via, final.ok) == ("rescue", True)
    assert final.waited_s == 3


async def test_v11_2_a_plain_timeout_leaves_waited_s_empty(make):
    world = make()
    world.clock.advance(60_000)
    world.channel_up()
    plan = await world.prepare()
    commands = LoopCommands(lambda loop_now: None)

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=0.1, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead, expires_ms=world.now() + 200_000)

    assert ack is None and final.waited_s is None


# ---------------------------------------------------------------- V11 (3)：prepare 自己出异常


async def test_v11_3_a_failing_judgement_falls_back_to_the_engine_and_raises_a_critical_alert(make, monkeypatch):
    world = make()
    world.clock.advance(60_000)

    async def broken() -> tuple[str, dict | None]:
        raise RuntimeError("状态文件读坏了")
    monkeypatch.setattr(world.channel, "_channel", broken)

    plan = await world.prepare("op-9")

    assert (plan.via, plan.ok) == ("engine", True)
    assert world.run.calls == []
    assert world.notifier.alerts == [{
        "level": rescue.AlertLevel.CRITICAL, "kind": "engine_rescue_failed",
        "message": "应急平仓通道的判断出错（RuntimeError），平仓指令已照原路交给引擎；引擎不在时这条指令不会执行，请联系项目总开发师",
        "dedupe_key": "engine_rescue_failed:op-9"}]


# ---------------------------------------------------------------- V11 (4)：通道 starting 时先判引擎


async def test_v11_4_a_starting_channel_with_an_alive_engine_goes_to_the_engine_without_the_gate(make):
    world = make(engine_alive=True)
    world.channel_up(state="starting", step="lock")

    plan = await world.prepare()

    assert (plan.via, plan.ok) == ("engine", True)
    assert world.gate_calls == 0 and world.run.calls == []


async def test_v11_4_a_starting_channel_with_a_dead_engine_closes_the_gate_and_waits_without_launching(make):
    world = make()
    world.clock.advance(60_000)
    world.channel_up(state="starting", step="lock")
    world.ticks.append(lambda now: world.channel_up(state="ready" if now >= T0 + 662_000 else "starting"))

    plan = await world.prepare()

    assert (plan.via, plan.ok) == ("rescue", True)
    assert world.gate_calls == 1 and world.run.calls == []
    assert plan.detail["start_waited_ms"] == 2_000


# ---------------------------------------------------------------- V11 (5)：等引擎时看到通道 starting


async def test_v11_5_a_channel_seen_starting_while_waiting_for_the_engine_is_waited_for_not_r3(make):
    """手动档、引擎刚死：等引擎的第 5 秒看到通道 starting，一直到第 50 秒才就绪（等引擎只到第 43 秒）。"""
    world = make(unit="manual", heartbeat_ms=T0 + 600_000 - 2_000)
    began = world.now()

    def channel(now: int) -> None:
        if now - began >= 50_000:
            world.channel_up()
        elif now - began >= 5_000:
            world.channel_up(state="starting", step="lock")
    world.ticks.append(channel)

    plan = await world.prepare()

    assert (plan.via, plan.ok, plan.message) == ("rescue", True, "")
    assert world.run.calls == [] and world.gate_calls == 1
    assert plan.detail["engine_waited_ms"] == 5_000 and plan.detail["start_waited_ms"] == 45_000


# ---------------------------------------------------------------- V11 (6)：_ran_since 要有证据


async def test_v11_6_a_lock_busy_channel_during_the_fallback_does_not_claim_the_engines_ack(make):
    world = make(engine_alive=True)
    plan = await world.prepare()
    world.procs.kill(ENGINE_PID)
    world.clock.advance(60_000)

    def busy() -> None:
        world.status(state="failed", reason="lock_busy", exit_code=3)
        due = world.now() + 2_000

        def tick(now: int) -> None:
            if now >= due and ENGINE_PID not in world.procs.alive:
                world.kit.start(boot_id="boot-c", pid=ENGINE_PID, started_ms=now - 20_000, heartbeat_ms=now - 5_000)
                write_pointer(world.root, boot_id="boot-c", pid=ENGINE_PID, started_ms=now - 20_000)
                world.procs.add(ENGINE_PID, ENGINE_CMD)
        world.ticks.append(tick)
    world.run.on_call = busy
    commands = FakeCommands(world, lambda now: dict(ACK) if ENGINE_PID in world.procs.alive else None)

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=1.0, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead, expires_ms=world.now() + 200_000)

    assert ack == ACK and final.via == "engine"
    assert len(world.run.calls) == 1


@pytest.mark.parametrize("fields, via", [
    ({"last_op_id": "op-1"}, "rescue"),
    ({"unacked_ops": ["op-1"]}, "rescue"),
    ({"last_op_id": "op-0"}, "engine"),
    ({"state": "failed", "reason": "internal_error", "last_op_id": "op-1"}, "engine"),
    ({"state": "exited", "reason": "idle", "last_op_id": "op-1"}, "rescue"),
], ids=["last-op", "unacked", "another-op", "failed", "exited-after-it"])
async def test_v11_6_only_the_status_file_proves_the_channel_ran_the_command(make, fields, via):
    world = make()
    world.procs.add(RESCUE_PID, RESCUE_CMD)
    doc = status_doc(world.now())
    doc.update(fields)
    write_json(world.root / "rescue_current.json", doc)
    engine_plan = RescuePlan("engine", True, "", world.channel._new_detail())

    final = await world.channel._ran_since(engine_plan, "op-1", None)

    assert final.via == via
    if via == "rescue":
        assert final.ok and final.detail["pid"] == RESCUE_PID and final.detail["problem"] is None


# ---------------------------------------------------------------- V11 (7)：回退也走 prepare 的锁


async def test_v11_7_two_operations_falling_back_at_once_start_the_channel_only_once(make, monkeypatch):
    monkeypatch.setattr(rescue, "RESCUE_ACK_SLICE_S", 0.02)
    world = make(engine_alive=True)
    first_plan = await world.prepare("op-1")
    second_plan = await world.prepare("op-2")
    world.procs.kill(ENGINE_PID)
    world.clock.advance(60_000)
    world.run.on_call = world.ready_after(3_000)

    def ack_for(name: str) -> Callable[[float], dict | None]:
        return lambda loop_now: dict(ACK, op_id=name) if RESCUE_PID in world.procs.alive else None

    results = await asyncio.gather(
        world.channel.wait_ack(LoopCommands(ack_for("op-1")), "op-1", wait_s=1.0, op_id="op-1", operator="alice",
                               plan=first_plan, on_dead=world.on_dead, expires_ms=world.now() + 200_000),
        world.channel.wait_ack(LoopCommands(ack_for("op-2")), "op-2", wait_s=1.0, op_id="op-2", operator="bob",
                               plan=second_plan, on_dead=world.on_dead, expires_ms=world.now() + 200_000))

    assert [ack["op_id"] for ack, _ in results] == ["op-1", "op-2"]
    assert [final.via for _, final in results] == ["rescue", "rescue"]
    assert len(world.run.calls) == 1
    assert [a["action"] for a in world.ledger.audits] == ["rescue.start"]


# ---------------------------------------------------------------- V11 (10)：_engine 在启动编号不一致时现读快照


async def test_v11_10_engine_rereads_the_snapshot_with_max_age_0_when_the_boot_id_differs(make):
    world = make(engine_alive=True, started_ms=T0 + 590_000, heartbeat_ms=T0 + 590_000)
    stale = world.reader.snapshot()                           # 旧的这一份：boot-a，启动中
    world.kit.start(boot_id="boot-b", pid=ENGINE_PID, started_ms=T0 + 595_000, heartbeat_ms=T0 + 599_000)
    write_pointer(world.root, boot_id="boot-b", pid=ENGINE_PID, started_ms=T0 + 595_000)
    asked: list[int] = []

    async def snapshot(max_age_ms: int = 1000):
        asked.append(max_age_ms)
        return stale if len(asked) == 1 else await asyncio.to_thread(world.reader.snapshot)
    world.channel._snapshot = snapshot

    state, beat = await world.channel._engine(max_age_ms=1000)

    assert asked == [1000, 0]
    assert beat.boot_id == "boot-b" and beat.heartbeat_ms == T0 + 599_000
    assert state == "alive"                                   # 用现读的那一份判：心跳已经动过


# ================================================================ 修补轮 FR-K（X1 §11 V12、V13）


# ---------------------------------------------------------------- V12 (1)（X1k-2-R8）：过期之后以 V11 (1) 的句子结束


async def test_frk_v12_1_manual_fallback_with_an_expired_command_ends_with_the_engine_sentence(make):
    """手动档、走引擎：引擎在等回执期间死了，回退时指令已经过期 → 不再多等，以 V11 (1) 引擎那一句结束（不是通用的超时句子）。"""
    world = make(unit="manual", engine_alive=True)
    plan = await world.prepare()
    assert plan.via == "engine"
    world.procs.kill(ENGINE_PID)
    world.clock.advance(60_000)                               # 不是刚死
    commands = FakeCommands(world, lambda now: None)

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=1.0, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead, expires_ms=world.now() - 1)

    assert ack is None
    assert (final.via, final.ok, final.message) == ("rescue", False, EXPIRED_ENGINE)
    assert final.detail["problem"] == "command_expired" and final.waited_s is None
    assert world.run.calls == [] and world.gate_calls == 1
    assert world.notifier.alerts == []                        # 手动档、过期：都不发 engine_rescue_failed


async def test_frk_v12_1_manual_fallback_before_the_expiry_still_waits_as_before(make):
    """回退时指令还没过期：照旧多等（谁先起来谁执行），到时是通用的超时（plan 仍是引擎那条路）。"""
    world = make(unit="manual", engine_alive=True)
    plan = await world.prepare()
    world.procs.kill(ENGINE_PID)
    world.clock.advance(60_000)
    commands = FakeCommands(world, lambda now: None)

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=0.3, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead, expires_ms=world.now() + 600_000)

    assert ack is None and final.via == "engine" and final.detail.get("problem") is None


async def test_frk_v12_1_a_channel_that_exits_a_second_time_after_the_expiry_ends_with_the_channel_sentence(make):
    """走通道：通道退出 → 再启动一次、就绪 → 又退出，这时指令已经过期 → 不再等，以 V11 (1) 通道那一句结束。"""
    world = make()
    world.clock.advance(60_000)
    world.channel_up()
    plan = await world.prepare()
    world.procs.kill(RESCUE_PID)
    world.status(state="exited", reason="signal", exit_code=0)
    up: list[int] = []

    def launched() -> None:
        due = world.now() + 2_000

        def tick(now: int) -> None:
            if not up and now >= due:
                world.channel_up()
                up.append(now)
            elif up and now < up[0] + 5_000:
                world.channel_up()                            # 再启动的通道活 5 秒
            elif up and RESCUE_PID in world.procs.alive:
                world.procs.kill(RESCUE_PID)                  # 第二次退出
                world.status(state="exited", reason="signal", exit_code=0)
        world.ticks.append(tick)
    world.run.on_call = launched
    commands = FakeCommands(world, lambda now: None)

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=1.0, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead, expires_ms=world.now() + 4_000)

    assert up and ack is None
    assert (final.via, final.ok, final.message) == ("rescue", False, EXPIRED_CHANNEL)
    assert final.detail["problem"] == "command_expired"
    assert len(world.run.calls) == 1 and final.detail["launches"] == 1      # 第二次退出之后没有再启动
    assert [a["kind"] for a in world.notifier.alerts] == ["engine_rescue_started"]


# ---------------------------------------------------------------- V13 (1)（TS1）：通道退出前已把这条列进 unacked_ops


async def test_frk_v13_1_a_channel_that_exits_with_the_command_unacked_is_not_relaunched(make):
    world = make()
    world.clock.advance(60_000)
    world.channel_up()
    plan = await world.prepare()
    world.procs.kill(RESCUE_PID)                              # 执行完、回执写不出来，退出了；指令还没过期
    world.status(state="exited", reason="bridge_unwritable", exit_code=1, unacked_ops=["op-1"])
    commands = FakeCommands(world, lambda now: None)
    loop = asyncio.get_running_loop()
    began = loop.time()

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=5.0, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead, expires_ms=world.now() + 200_000)

    assert ack is None and final.via == "rescue" and final.detail["problem"] == "ack_unwritten"
    assert world.run.calls == [] and world.ledger.audits == [] and world.notifier.alerts == []
    assert loop.time() - began < 4.0                          # 不等到终点：看到就结束


async def test_frk_v13_1_an_ack_that_is_already_there_wins_over_the_unacked_list(make):
    world = make()
    world.clock.advance(60_000)
    world.channel_up()
    plan = await world.prepare()
    world.procs.kill(RESCUE_PID)
    world.status(state="exited", reason="signal", exit_code=0, unacked_ops=["op-1"])
    seen: list[int] = []

    def ack_when(now: int) -> dict | None:
        seen.append(now)
        return dict(ACK) if len(seen) >= 3 else None              # 判 unacked_ops 之前最后看一眼时看到
    commands = FakeCommands(world, ack_when)

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=1.0, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead, expires_ms=world.now() + 200_000)

    assert ack == ACK and final.via == "rescue" and world.run.calls == []


# ---------------------------------------------------------------- V12 (5)：补测试


async def test_frk_r13_a_command_that_expires_while_the_channel_is_being_relaunched_gets_no_second_launch(make):
    """X1k-2-R13：通道退出、指令还没过期 → 再启动；之后一直看不到通道，满 45 秒要发第二次时指令已过期 → 不发，通道那一句。"""
    world = make()
    world.clock.advance(60_000)
    world.channel_up()
    plan = await world.prepare()
    world.procs.kill(RESCUE_PID)
    world.status(state="exited", reason="signal", exit_code=0)
    commands = FakeCommands(world, lambda now: None)          # 启动命令成功，但通道一直不出现

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=1.0, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead, expires_ms=world.now() + 20_000)

    assert ack is None
    assert (final.via, final.ok, final.message) == ("rescue", False, EXPIRED_CHANNEL)
    assert final.detail["problem"] == "command_expired"
    assert len(world.run.calls) == 1                          # 没有发第二次启动命令
    assert [a["kind"] for a in world.notifier.alerts] == ["engine_rescue_started"]


async def test_frk_s1_another_operation_does_not_reuse_an_expired_fallback_plan(make):
    """X1k-2-S1：甲回退时指令已过期、_prepare 正在等刚死的引擎；乙同时 prepare → 乙不拿甲的 command_expired，自己做一遍。"""
    world = make(heartbeat_ms=T0 + 600_000 - 2_000)            # 引擎刚死（心跳 2 秒前）
    world.run.on_call = world.ready_after(2_000)

    async def second() -> RescuePlan:
        while world.channel._inflight is None:                 # 甲先进锁、开始判断
            await asyncio.sleep(0)
        assert not world.channel._inflight.done()
        return await world.prepare("op-b")

    first_plan, second_plan = await asyncio.gather(
        world.channel.prepare(op_id="op-a", operator="alice", on_dead=world.on_dead, expires_ms=world.now() - 1),
        second())

    assert first_plan.detail["problem"] == "command_expired" and not first_plan.ok
    assert (second_plan.via, second_plan.ok) == ("rescue", True)
    assert second_plan.detail["problem"] is None and second_plan.detail["launches"] == 1
    assert len(world.run.calls) == 1
    assert [a["after"]["op_id"] for a in world.ledger.audits] == ["op-b"]


async def test_frk_s2_ran_since_finds_the_command_on_its_second_look(make):
    """X1k-2-S2：回执到了、通道在运行，第一次读状态文件还没记上这条；隔 1 秒第二次读到 → 改记走通道。"""
    world = make()
    world.channel_up()
    looks: list[int] = []
    real_channel = world.channel._channel

    async def counted():
        looks.append(world.now())
        return await real_channel()
    world.channel._channel = counted
    def recorded(now: int) -> None:                           # 通道记上了 last_op_id
        doc = status_doc(now)
        doc["last_op_id"] = "op-1"
        write_json(world.root / "rescue_current.json", doc)
    world.ticks.append(recorded)
    engine_plan = RescuePlan("engine", True, "", world.channel._new_detail())

    final = await world.channel._ran_since(engine_plan, "op-1", None)

    assert len(looks) == 2 and looks[1] - looks[0] == 1_000
    assert (final.via, final.ok) == ("rescue", True) and final.detail["pid"] == RESCUE_PID


async def test_frk_r5_engine_fallback_with_a_channel_ready_after_the_original_deadline_still_gets_the_ack(make,
                                                                                                         monkeypatch):
    """X1k-2-R5：走引擎、引擎死了，通道就绪时原终点（1 秒）已过；回执在就绪后 0.3 秒到 → 照样拿到（终点推到就绪 + wait_s）。"""
    monkeypatch.setattr(rescue, "RESCUE_ACK_SLICE_S", 0.02)
    world = make(engine_alive=True)
    plan = await world.prepare()
    world.procs.kill(ENGINE_PID)
    world.clock.advance(60_000)
    world.run.on_call = world.ready_after(3_000)
    slow_sleeps(world, 0.4)
    loop = asyncio.get_running_loop()
    ready_at: list[float] = []

    def ack_when(loop_now: float) -> dict | None:
        if RESCUE_PID in world.procs.alive and not ready_at:
            ready_at.append(loop_now)
        return dict(ACK) if ready_at and loop_now >= ready_at[0] + 0.3 else None
    commands = LoopCommands(ack_when)
    began = loop.time()

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=1.0, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead, expires_ms=world.now() + 200_000)

    assert ready_at and ready_at[0] - began > 1.0
    assert ack == ACK and (final.via, final.ok) == ("rescue", True)
    assert len(world.run.calls) == 1 and world.gate_calls == 1


# ---------------------------------------------------------------- V12 (5) R1、V12 (6) R10：tests/conftest.py 的第三道保险


def _root_conftest(request) -> Any:
    target = Path(__file__).resolve().parents[2] / "conftest.py"
    for plugin in request.config.pluginmanager.get_plugins():
        path = getattr(plugin, "__file__", None)
        if path and Path(path).resolve() == target:
            return plugin
    pytest.fail(f"找不到 {target}")


def _safeguard_body(module: Any) -> Callable[..., Any]:
    fixture = module._no_real_systemctl
    body = getattr(fixture, "_fixture_function", None) or getattr(fixture, "__wrapped__", None)
    if body is None:
        pytest.fail("取不到第三道保险夹具的函数体（pytest 的内部写法变了），这条用例要跟着改")
    return body


def test_frk_r1_the_third_safeguard_covers_a_kernel_imported_only_inside_the_test(request):
    """X1k-2-R1：夹具运行时 dmr_kernel 一个模块都没导入，测试函数里才 ``from dmr_kernel.bridge import rescue``：
    拿到的仍是换掉的函数，一调就让测试失败。"""
    import sys

    body = _safeguard_body(_root_conftest(request))
    saved = {name: mod for name, mod in sys.modules.items() if name == "dmr_kernel" or name.startswith("dmr_kernel.")}
    patch = pytest.MonkeyPatch()
    try:
        for name in saved:
            del sys.modules[name]
        steps = body(patch)
        original = next(steps)                                 # 夹具运行：此时 sys.modules 里没有 dmr_kernel
        from dmr_kernel.bridge import rescue as late           # 测试函数里才导入
        assert late is not rescue                              # 是重新加载的那一份
        assert (original.__module__, original.__name__) == ("dmr_kernel.bridge.rescue", "real_systemctl_run")
        assert late.real_systemctl_run is not original
        with pytest.raises(pytest.fail.Exception, match="测试走到了真的 real_systemctl_run"):
            late.real_systemctl_run(["/usr/bin/systemctl", "--user", "start", "--no-block", UNIT],
                                    env={"PATH": "/usr/bin:/bin"}, timeout=10.0)
        late.real_systemctl_run.calls.clear()                  # 故意调的：清掉，收尾不判失败
        with pytest.raises(StopIteration):
            next(steps)
    finally:
        patch.undo()
        for name in [n for n in sys.modules if n == "dmr_kernel" or n.startswith("dmr_kernel.")]:
            del sys.modules[name]
        sys.modules.update(saved)
    assert rescue.real_systemctl_run.__name__ == "refuse"      # 本条用例自己的保险仍在


def test_frk_r10_a_missing_kernel_dependency_is_tried_only_once_and_other_failures_are_retried(request,
                                                                                              monkeypatch):
    """X1k-2-R10：控制台环境（缺内核的第三方依赖）第一次导入失败后记模块级标志，之后不再试；dmr_kernel 自己的导入错误不记标志。"""
    import builtins

    module = _root_conftest(request)
    body = _safeguard_body(module)
    assert module._KERNEL_DEPS_MISSING is False
    monkeypatch.setattr(module, "_KERNEL_DEPS_MISSING", False)   # 收尾时放回 False
    real_import = builtins.__import__
    attempts: list[str] = []

    def importer(error: BaseException):
        def fake(name, *args, **kwargs):
            if name == "dmr_kernel.bridge":
                attempts.append(name)
                raise error
            return real_import(name, *args, **kwargs)
        return fake

    def run_fixture() -> Any:
        steps = body(pytest.MonkeyPatch())
        value = next(steps)
        with pytest.raises(StopIteration):
            next(steps)
        return value

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(builtins, "__import__", importer(ImportError("dmr_kernel 自己坏了")))
        assert [run_fixture(), run_fixture()] == [None, None]
    assert attempts == ["dmr_kernel.bridge", "dmr_kernel.bridge"] and module._KERNEL_DEPS_MISSING is False

    attempts.clear()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(builtins, "__import__",
                      importer(ModuleNotFoundError("No module named 'sqlalchemy'", name="sqlalchemy")))
        assert [run_fixture(), run_fixture(), run_fixture()] == [None, None, None]
    assert attempts == ["dmr_kernel.bridge"]                  # 只试了一次
    assert module._KERNEL_DEPS_MISSING is True


# ================================================================ 修补轮二 FR2-K（X1 §11 V14 (6)）
#
# 全部是追加的用例，上面的用例一个字没动。


async def test_fr2_6_a_stuck_channel_in_the_fallback_with_an_expired_command_ends_with_the_engine_sentence(make):
    """FR-K-S8：走引擎、引擎在等回执期间死了；回退时通道卡住（R5）而指令已经过期 → 不再多等，以 V11 (1) 引擎那一句结束。"""
    world = make(engine_alive=True)
    plan = await world.prepare()
    assert plan.via == "engine"
    world.procs.kill(ENGINE_PID)
    world.clock.advance(60_000)                               # 不是刚死
    world.channel_up(loop_ms=world.now() - 60_000)            # 通道进程在、心跳在动，但一圈卡了 60 秒：stuck
    commands = FakeCommands(world, lambda now: None)

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=1.0, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead, expires_ms=world.now() - 1)

    assert ack is None
    assert (final.via, final.ok, final.message) == ("rescue", False, EXPIRED_ENGINE)
    assert final.detail["problem"] == "command_expired" and final.waited_s is None
    assert commands.calls == 2                                # 第一片 + 最后看一眼，没有再多等
    assert world.run.calls == [] and world.gate_calls == 1
    assert [a["kind"] for a in world.notifier.alerts] == ["engine_rescue_failed"]    # 回退里 R5 照样告警（V11）
    assert world.notifier.alerts[0]["message"] == FALLBACK_FAILED.format(reason="在运行但没有响应")   # §11 V15 (1) 改


async def test_fr2_6_a_stuck_channel_in_the_fallback_with_an_ack_at_the_last_look_uses_the_ack(make):
    world = make(engine_alive=True)
    plan = await world.prepare()
    world.procs.kill(ENGINE_PID)
    world.clock.advance(60_000)
    world.channel_up(loop_ms=world.now() - 60_000)
    looks: list[int] = []

    def ack_when(now: int) -> dict | None:
        looks.append(now)
        return dict(ACK) if len(looks) >= 3 else None         # 第一片里两次都没有；最后看一眼时有了
    commands = FakeCommands(world, ack_when)

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=1.0, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead, expires_ms=world.now() - 1)

    assert ack == ACK and final.via == "engine"


async def test_fr2_6_a_stuck_channel_in_the_fallback_before_the_expiry_still_waits_as_before(make):
    """回退没就绪、指令还没过期：照旧多等（谁先起来谁执行），到时是通用的超时（plan 仍是引擎那条路）。"""
    world = make(engine_alive=True)
    plan = await world.prepare()
    world.procs.kill(ENGINE_PID)
    world.clock.advance(60_000)
    world.channel_up(loop_ms=world.now() - 60_000)
    commands = FakeCommands(world, lambda now: None)

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=0.3, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead, expires_ms=world.now() + 600_000)

    assert ack is None and final.via == "engine" and final.detail.get("problem") is None
    assert commands.calls > 2


async def test_fr2_6_a_channel_that_fails_to_start_in_the_fallback_after_the_expiry_ends_with_the_engine_sentence(
        make):
    """回退里启动通道后它报失败（R4），这时指令已经过期 → 同样以 V11 (1) 引擎那一句结束。"""
    world = make(engine_alive=True)
    plan = await world.prepare()
    world.procs.kill(ENGINE_PID)
    world.clock.advance(60_000)
    expires = world.now() + 1_500                             # 启动命令发出时还没过期

    def fails_after_launch() -> None:
        due = world.now() + 2_000

        def tick(now: int) -> None:
            if now >= due:
                world.status(state="failed", reason="exchange_unreachable", exit_code=1)
        world.ticks.append(tick)
    world.run.on_call = fails_after_launch
    commands = FakeCommands(world, lambda now: None)

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=1.0, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead, expires_ms=expires)

    assert ack is None
    assert (final.via, final.ok, final.message) == ("rescue", False, EXPIRED_ENGINE)
    assert final.detail["problem"] == "command_expired" and len(world.run.calls) == 1
    assert [a["kind"] for a in world.notifier.alerts] == ["engine_rescue_started", "engine_rescue_failed"]


# ================================================================ 修补轮三 FR3-K（X1 §11 V15 (1)）
#
# 追加的用例；上面只改了 V14 (6) 那条 R5 用例的告警文字一行（V15 (1) 改了这条告警）。

FALLBACK_FAILED = ("平仓指令已经写出、交给引擎；应急平仓通道没能起来（{reason}），结果以操作记录为准，请先看持仓页")


def _fallback_failed_alerts(world: World) -> list[dict]:
    return [a for a in world.notifier.alerts if a["kind"] == "engine_rescue_failed"]


async def _engine_dies_and_wait(world: World, *, wait_s: float = 1.0) -> tuple[dict | None, RescuePlan]:
    """走引擎、引擎在等回执期间死了（不是刚死），指令还远没过期：回退里起通道。"""
    plan = await world.prepare()
    assert plan.via == "engine" and world.run.calls == []
    world.procs.kill(ENGINE_PID)
    world.clock.advance(60_000)
    commands = FakeCommands(world, lambda now: None)
    return await world.channel.wait_ack(commands, "op-1", wait_s=wait_s, op_id="op-1", operator="alice", plan=plan,
                                        on_dead=world.on_dead, expires_ms=world.now() + 3_600_000)


async def test_fr3_1_a_failing_start_command_in_the_fallback_raises_the_fallback_sentence(make):
    """FR2-K-S3：回退里启动命令失败（R1）：告警不再说「指令没有发出」，改用回退专用的那句。"""
    world = make(engine_alive=True, run=FakeRun(returncode=5, stderr="Failed to start x.service: Unit not found."))

    ack, final = await _engine_dies_and_wait(world)

    assert ack is None and final.via == "engine"              # 指令已经在目录里，照旧等（谁先起来谁执行）
    alerts = _fallback_failed_alerts(world)
    assert len(alerts) == 1
    assert alerts[0] == {"level": rescue.AlertLevel.CRITICAL, "kind": "engine_rescue_failed",
                         "message": FALLBACK_FAILED.format(reason="启动失败：Failed to start x.service: Unit not found."),
                         "dedupe_key": "engine_rescue_failed:op-1"}
    assert "指令没有发出" not in alerts[0]["message"]


async def test_fr3_1_a_channel_that_exits_after_its_start_in_the_fallback_raises_the_fallback_sentence(make):
    """回退里通道启动后报失败（R4），指令还没过期。"""
    world = make(engine_alive=True)

    def fails_after_launch() -> None:
        due = world.now() + 2_000

        def tick(now: int) -> None:
            if now >= due:
                world.status(state="failed", reason="exchange_unreachable", exit_code=1)
        world.ticks.append(tick)
    world.run.on_call = fails_after_launch

    ack, final = await _engine_dies_and_wait(world)

    assert ack is None and final.via == "engine" and len(world.run.calls) == 1
    assert [a["kind"] for a in world.notifier.alerts] == ["engine_rescue_started", "engine_rescue_failed"]
    assert world.notifier.alerts[1]["message"] == FALLBACK_FAILED.format(reason="启动后退出：连不上交易所")


async def test_fr3_1_a_channel_never_ready_in_the_fallback_raises_the_fallback_sentence(make):
    """回退里通道 90 秒内没有就绪（R2）。"""
    world = make(engine_alive=True)

    ack, final = await _engine_dies_and_wait(world)

    assert ack is None and final.via == "engine" and len(world.run.calls) == 2
    alerts = _fallback_failed_alerts(world)
    assert [a["message"] for a in alerts] == [FALLBACK_FAILED.format(reason="90 秒内没有就绪：没有看到通道的状态文件")]


async def test_fr3_1_a_lock_failure_in_the_fallback_raises_the_fallback_sentence(make):
    """回退里通道报拿不到锁、5 秒内引擎也没回来（R6）。"""
    world = make(engine_alive=True)

    def lock_busy_after_launch() -> None:
        due = world.now() + 1_000

        def tick(now: int) -> None:
            if now >= due:
                world.status(state="failed", reason="lock_busy", exit_code=1)
        world.ticks.append(tick)
    world.run.on_call = lock_busy_after_launch

    ack, final = await _engine_dies_and_wait(world)

    assert ack is None and final.via == "engine"
    alerts = _fallback_failed_alerts(world)
    assert [a["message"] for a in alerts] == [FALLBACK_FAILED.format(reason="拿不到引擎的进程锁")]


async def test_fr3_1_outside_the_fallback_the_alerts_keep_the_r_sentences(make):
    """不是回退（操作一开始的第 1–5 步，指令还没写）：告警仍是 R 句子原文。"""
    world = make(run=FakeRun(returncode=5, stderr="Unit not found."))
    world.clock.advance(60_000)

    plan = await world.prepare()

    assert plan.message == R1_TEXT.format(line="Unit not found.")
    assert [a["message"] for a in _fallback_failed_alerts(world)] == [R1_TEXT.format(line="Unit not found.")]


async def test_fr3_1_the_fallback_operation_result_text_is_unchanged(make):
    """回退没就绪、指令已过期：操作结果仍是 V11 (1) 引擎那一句；只有告警换了文字。"""
    world = make(engine_alive=True, run=FakeRun(returncode=5, stderr="Unit not found."))
    plan = await world.prepare()
    world.procs.kill(ENGINE_PID)
    world.clock.advance(60_000)
    commands = FakeCommands(world, lambda now: None)

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=1.0, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead, expires_ms=world.now() - 1)

    assert ack is None and (final.via, final.ok, final.message) == ("rescue", False, EXPIRED_ENGINE)
    assert world.run.calls == []                                # 已过期：不再启动通道，不发启动失败的告警
    assert _fallback_failed_alerts(world) == []


# ================================================================ 修补轮四 FR4-K（X1 §11 V17 (1)、(2)）
#
# 追加的用例；上面的用例一个字没动。

CHANNEL_RELAUNCH_FAILED = ("平仓指令已经写出、交给应急平仓通道；通道退出后再启动没能起来（{reason}），结果以操作记录为准，"
                           "请先看持仓页")


async def _channel_exits_and_wait(world: World, *, wait_s: float = 1.0) -> tuple[dict | None, RescuePlan]:
    """走通道（通道一开始就绪、没有启动过）；等回执期间通道退出（没把这条列进 unacked_ops），指令还远没过期：再启动一次。"""
    world.clock.advance(60_000)
    world.channel_up()
    plan = await world.prepare()
    assert (plan.via, plan.ok, plan.message) == ("rescue", True, "") and world.run.calls == []
    world.procs.kill(RESCUE_PID)
    world.status(state="exited", reason="signal", exit_code=0)
    commands = FakeCommands(world, lambda now: None)
    return await world.channel.wait_ack(commands, "op-1", wait_s=wait_s, op_id="op-1", operator="alice", plan=plan,
                                        on_dead=world.on_dead, expires_ms=world.now() + 3_600_000)


async def test_fr4_1_a_failing_relaunch_on_the_channel_path_raises_the_channel_sentence(make):
    """V17 (1)（FR3-K-S1 / R2）：走通道、通道退出后再启动命令失败（R1）：告警是通道专用的那句，不再说「指令没有发出」。"""
    world = make(run=FakeRun(returncode=5, stderr="Failed to start x.service: Unit not found."))

    ack, final = await _channel_exits_and_wait(world)

    assert ack is None and len(world.run.calls) == 1
    alerts = _fallback_failed_alerts(world)
    assert len(alerts) == 1
    assert alerts[0] == {"level": rescue.AlertLevel.CRITICAL, "kind": "engine_rescue_failed",
                         "message": CHANNEL_RELAUNCH_FAILED.format(
                             reason="启动失败：Failed to start x.service: Unit not found."),
                         "dedupe_key": "engine_rescue_failed:op-1"}
    assert alerts[0]["message"] == ("平仓指令已经写出、交给应急平仓通道；通道退出后再启动没能起来（启动失败：Failed to start "
                                    "x.service: Unit not found.），结果以操作记录为准，请先看持仓页")
    assert "指令没有发出" not in alerts[0]["message"]
    # 操作结果不变：仍是走通道、没有 R 句子（到时是通用的超时，由调用方记「结果未知」）
    assert (final.via, final.ok, final.message) == ("rescue", True, "")
    assert final.detail["problem"] == "launch_failed" and final.detail["launches"] == 1


async def test_fr4_1_a_relaunched_channel_that_reports_a_failure_raises_the_channel_sentence(make):
    """走通道、再启动之后通道报失败（R4）：通道专用的那句，原因「启动后退出：…」。"""
    world = make()

    def fails_after_launch() -> None:
        due = world.now() + 2_000

        def tick(now: int) -> None:
            if now >= due:
                world.status(state="failed", reason="exchange_unreachable", exit_code=1)
        world.ticks.append(tick)
    world.run.on_call = fails_after_launch

    ack, final = await _channel_exits_and_wait(world)

    assert ack is None and len(world.run.calls) == 1
    assert [a["kind"] for a in world.notifier.alerts] == ["engine_rescue_started", "engine_rescue_failed"]
    assert world.notifier.alerts[1]["message"] == CHANNEL_RELAUNCH_FAILED.format(reason="启动后退出：连不上交易所")
    assert (final.via, final.ok, final.message) == ("rescue", True, "")


async def test_fr4_1_a_relaunched_channel_that_hangs_raises_the_channel_sentence(make):
    """走通道、再启动之后通道卡住（R5）：通道专用的那句，原因「在运行但没有响应」。"""
    world = make()

    def hangs_after_launch() -> None:
        due = world.now() + 2_000

        def tick(now: int) -> None:
            if now >= due:
                world.channel_up(loop_ms=now - 60_000)
        world.ticks.append(tick)
    world.run.on_call = hangs_after_launch

    ack, final = await _channel_exits_and_wait(world)

    assert ack is None
    assert [a["message"] for a in _fallback_failed_alerts(world)] == [
        CHANNEL_RELAUNCH_FAILED.format(reason="在运行但没有响应")]


async def test_fr4_1_the_engine_fallback_and_the_first_preparation_keep_their_own_sentences(make):
    """防回归：引擎那条路的回退仍是 V15 (1) 那句；操作一开始（指令还没写）仍是 R 句子。"""
    world = make(engine_alive=True, run=FakeRun(returncode=5, stderr="Unit not found."))
    await _engine_dies_and_wait(world)
    assert [a["message"] for a in _fallback_failed_alerts(world)] == [
        FALLBACK_FAILED.format(reason="启动失败：Unit not found.")]

    other = make(run=FakeRun(returncode=5, stderr="Unit not found."))
    other.clock.advance(60_000)
    await other.prepare()
    assert [a["message"] for a in _fallback_failed_alerts(other)] == [R1_TEXT.format(line="Unit not found.")]


async def test_fr4_2_a_channel_that_hangs_after_its_start_in_the_fallback_raises_the_fallback_sentence(make):
    """V17 (2)（FR3-K-R1 / S2）：回退里启动之后通道变 stuck（_start_and_wait 循环里那一处 R5）。"""
    world = make(engine_alive=True)

    def hangs_after_launch() -> None:
        due = world.now() + 2_000

        def tick(now: int) -> None:
            if now >= due:
                world.channel_up(loop_ms=now - 60_000)
        world.ticks.append(tick)
    world.run.on_call = hangs_after_launch

    ack, final = await _engine_dies_and_wait(world)

    assert ack is None and final.via == "engine" and len(world.run.calls) == 1
    assert [a["kind"] for a in world.notifier.alerts] == ["engine_rescue_started", "engine_rescue_failed"]
    assert world.notifier.alerts[1]["message"] == FALLBACK_FAILED.format(reason="在运行但没有响应")


async def test_fr4_2_a_second_start_command_failing_in_the_fallback_raises_the_fallback_sentence(make):
    """回退里第一次启动命令成功、45 秒还看不到通道，第二次启动命令失败（再启动那一处 R1）。"""
    world = make(engine_alive=True)

    def second_fails() -> None:
        if len(world.run.calls) == 2:
            world.run.returncode, world.run.stderr = 5, "Job for x.service failed."
    world.run.on_call = second_fails

    ack, final = await _engine_dies_and_wait(world)

    assert ack is None and final.via == "engine" and len(world.run.calls) == 2
    assert [a["kind"] for a in world.notifier.alerts] == ["engine_rescue_started", "engine_rescue_failed"]
    assert world.notifier.alerts[1]["message"] == FALLBACK_FAILED.format(reason="启动失败：Job for x.service failed.")


def _starting_then_stuck(world: World, *, from_start: bool) -> None:
    """关闸之后第 3 次 sleep 起通道变 stuck；在那之前是 starting（``from_start`` 为假时关闸前没有通道）。"""
    after_gate: list[int] = []

    def tick(now: int) -> None:
        if world.gate_calls:
            after_gate.append(now)
        if len(after_gate) >= 3:
            world.channel_up(loop_ms=now - 60_000)
        elif after_gate or from_start:
            world.channel_up(state="starting", step="lock")
    world.ticks.append(tick)


async def test_fr4_2_a_channel_already_starting_in_the_fallback_raises_the_fallback_sentence(make):
    """回退的第 1 步看到通道 starting、引擎不在（launch=False 的第一条路），之后通道卡住。"""
    world = make(engine_alive=True)
    plan = await world.prepare()
    world.procs.kill(ENGINE_PID)
    world.clock.advance(60_000)
    world.channel_up(state="starting", step="lock")
    _starting_then_stuck(world, from_start=True)
    commands = FakeCommands(world, lambda now: None)

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=1.0, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead, expires_ms=world.now() + 3_600_000)

    assert ack is None and final.via == "engine"
    assert world.run.calls == [] and world.gate_calls == 1      # 没有启动过（通道是别人起的）
    assert [a["message"] for a in _fallback_failed_alerts(world)] == [FALLBACK_FAILED.format(reason="在运行但没有响应")]


async def test_fr4_2_a_channel_seen_starting_while_waiting_for_the_engine_in_the_fallback_raises_the_fallback_sentence(
        make):
    """回退里引擎刚死、等它恢复时看到通道 starting（launch=False 的第二条路），之后通道卡住。"""
    world = make(engine_alive=True, heartbeat_ms=T0 + 600_000 - 2_000)
    plan = await world.prepare()
    assert plan.via == "engine"
    world.procs.kill(ENGINE_PID)                                 # 不拨时钟：心跳还在 45 秒内，是「刚死」
    _starting_then_stuck(world, from_start=False)
    commands = FakeCommands(world, lambda now: None)

    ack, final = await world.channel.wait_ack(commands, "op-1", wait_s=1.0, op_id="op-1", operator="alice", plan=plan,
                                              on_dead=world.on_dead, expires_ms=world.now() + 3_600_000)

    assert ack is None and final.via == "engine"
    assert world.run.calls == [] and world.gate_calls == 1
    assert [a["message"] for a in _fallback_failed_alerts(world)] == [FALLBACK_FAILED.format(reason="在运行但没有响应")]

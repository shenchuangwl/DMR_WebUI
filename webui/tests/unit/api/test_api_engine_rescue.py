"""``/state.engine.rescue``（P4 补充约定 X1 §3.10）：通道开关三种取值、八种 ``phase``、``stage``、视图出错时 ``/state`` 仍是 200。

装配是真的（``build_kernel(引擎模式的设置)``），引擎一侧是 ``tmp_path`` 里的假账本和指向文件；装配好的通道对象换成一个
注入了假进程表、假 ``sleep`` 的 ``RescueChannel``（判法、文件读法和装配出来的完全相同，只是不碰本机的 ``/proc``）。
启动命令一律是不会被调到的假函数；不起进程、不开端口。
"""
from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from dmr_kernel.bridge import rescue
from dmr_kernel.bridge.rescue import RescueChannel
from dmr_kernel.core.clock import ManualClock
from dmr_kernel.core.scheduler import build_kernel
from dmr_kernel.settings import load_settings
from tests.support.fake_adapter import FakeAdapter
from tests.unit.bridge.bridge_kit import T0, make_engine, write_json, write_pointer
from tests.unit.listsync.listsync_world import make_instrument

BASE = "/api/v1"
NOW = T0 + 60_000
ENGINE_PID, RESCUE_PID = 4242, 6161
ENGINE_CMD = "/venv/bin/python -B bit/bit_multi_main.py"
RESCUE_CMD = "/venv/bin/python -B bit/bit_multi_rescue.py"
UNIT = "dmr-engine-rescue.service"
RESCUE_KEYS = ["configured", "unit", "engine_state", "phase", "stage", "mode", "pid", "started_ms", "heartbeat_ms",
               "commands_done", "idle_deadline_ms", "last", "message"]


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


def never_run(*args, **kwargs):
    raise AssertionError("这些用例不该执行启动命令")


class World:
    def __init__(self, kernel, client, engine_kit, clock: ManualClock, bridge: Path, procs: Procs) -> None:
        self.kernel, self.client, self.kit, self.clock, self.bridge, self.procs = (
            kernel, client, engine_kit, clock, bridge, procs)
        self.sleeps: asyncio.Queue | None = None

    @property
    def channel(self) -> RescueChannel | None:
        return getattr(self.kernel.engine, "rescue", None)

    async def state(self) -> dict:
        self.clock.advance(1000)                                     # 让快照缓存、视图缓存过期
        response = await self.client.get(BASE + "/state")
        assert response.status_code == 200, response.text
        return response.json()

    def status(self, **fields: Any) -> None:
        now = self.clock.now_ms()
        doc = {"schema": 1, "pid": RESCUE_PID, "started_ms": now - 5_000, "heartbeat_ms": now, "loop_ms": now,
               "mode": "dry", "program": "short", "state": "ready", "step": None, "reason": None, "exit_code": None,
               "engine_boot_id": "boot-a", "commands_done": 2, "last_op_id": "c-1", "unacked_ops": [],
               "idle_deadline_ms": now + 180_000, "rss_kb": 300_000}
        doc.update(fields)
        write_json(self.bridge / "rescue_current.json", doc)


@asynccontextmanager
async def engine_app(tmp_path: Path, *, unit: str | None, sleep=None):
    clock = ManualClock(NOW)
    bridge = tmp_path / "data" / "bit_multi"                           # 缺省的桥接目录（单元名档只认它）
    kit = make_engine(bridge, pid=ENGINE_PID, started_ms=T0, heartbeat_ms=NOW)
    adapter = FakeAdapter()
    adapter.set_read("load_instruments", [make_instrument("EULUSDT")])
    env = {"DMR_ENV": "engine", "DMR_VAR_DIR": str(tmp_path / "var"), "DMR_BACKUP_DIR": str(tmp_path / "backup"),
           "DMR_BRIDGE_DIR": str(bridge)}
    if unit is not None:
        env["DMR_ENGINE_RESCUE_UNIT"] = unit
    settings = load_settings(env, webui_root=tmp_path / "webui")
    kernel = build_kernel(settings, clock=clock, adapter=adapter)
    procs = Procs()
    if kernel.engine.rescue is not None:
        assembled = kernel.engine.rescue
        kernel.engine.rescue = RescueChannel(root=assembled.root, clock=clock, unit=assembled.unit,
                                             snapshot=kernel.engine.snapshot, ledger=kernel.ledger,
                                             notifier=kernel.notifier, run=never_run, pid_alive=procs.pid_alive,
                                             cmdline_of=procs.cmdline_of, sleep=sleep or asyncio.sleep)
    try:
        await kernel.start(serve_http=False, run_jobs=False)
        headers = {"Authorization": f"Bearer {kernel.app.state.ctx.local_token}"}
        async with kernel.app.router.lifespan_context(kernel.app):
            transport = httpx.ASGITransport(app=kernel.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://kernel.test", headers=headers) as client:
                yield World(kernel, client, kit, clock, bridge, procs)
    finally:
        await kernel.stop()
        kit.close()


# ================================================================ 开关三种取值


async def test_without_the_switch_state_engine_has_no_rescue_key(tmp_path):
    async with engine_app(tmp_path, unit=None) as world:
        assert world.channel is None
        state = await world.state()
        assert "rescue" not in state["engine"]


@pytest.mark.parametrize("unit, configured, shown_unit", [("manual", "manual", None), (UNIT, "unit", UNIT)])
async def test_with_the_switch_state_engine_has_the_13_keys(tmp_path, unit, configured, shown_unit):
    async with engine_app(tmp_path, unit=unit) as world:
        world.procs.add(ENGINE_PID, ENGINE_CMD)
        rescue_view = (await world.state())["engine"]["rescue"]
        assert list(rescue_view) == RESCUE_KEYS
        assert (rescue_view["configured"], rescue_view["unit"]) == (configured, shown_unit)
        assert (rescue_view["engine_state"], rescue_view["phase"], rescue_view["message"]) == ("alive", "engine", "")


# ================================================================ 八种 phase


async def test_phase_active_starting_and_stuck_follow_the_channel(tmp_path):
    async with engine_app(tmp_path, unit=UNIT) as world:
        world.procs.add(RESCUE_PID, RESCUE_CMD)
        world.clock.advance(1000)
        world.status()
        view = (await world.state())["engine"]["rescue"]
        assert list(view) == RESCUE_KEYS
        now = world.clock.now_ms()
        assert (view["phase"], view["message"], view["engine_state"]) == ("active", "应急平仓通道运行中", "dead")
        assert (view["mode"], view["pid"], view["commands_done"]) == ("dry", RESCUE_PID, 2)
        assert view["heartbeat_ms"] == now - 1000 and view["started_ms"] == now - 6000
        assert view["idle_deadline_ms"] == now - 1000 + 180_000 and view["last"] is None

        world.status(state="starting", step="lock", loop_ms=None)
        view = (await world.state())["engine"]["rescue"]
        assert (view["phase"], view["message"]) == ("starting", "应急平仓通道启动中")

        world.status(loop_ms=world.clock.now_ms() - 40_000)
        view = (await world.state())["engine"]["rescue"]
        assert (view["phase"], view["message"]) == ("stuck", "应急平仓通道在运行但没有响应")
        assert list(view) == RESCUE_KEYS


async def test_phase_unavailable_without_a_pointer(tmp_path):
    async with engine_app(tmp_path, unit=UNIT) as world:
        os.unlink(world.bridge / "engine_current.json")
        view = (await world.state())["engine"]["rescue"]
        assert (view["engine_state"], view["phase"], view["message"]) == (
            "unknown", "unavailable", "读不到引擎的指向文件，应急平仓通道用不了")
        assert list(view) == RESCUE_KEYS


async def test_phase_engine_starting(tmp_path):
    async with engine_app(tmp_path, unit=UNIT) as world:
        now = world.clock.now_ms()
        world.kit.start(boot_id="boot-b", pid=ENGINE_PID, started_ms=now, heartbeat_ms=now)
        write_pointer(world.bridge, boot_id="boot-b", pid=ENGINE_PID, started_ms=now)
        world.procs.add(ENGINE_PID, ENGINE_CMD)
        view = (await world.state())["engine"]["rescue"]
        assert (view["engine_state"], view["phase"], view["message"]) == (
            "starting", "engine_starting", "引擎正在启动，还没有开始执行指令")


@pytest.mark.parametrize("unit, phase, message", [
    (UNIT, "available", "引擎没在运行：平仓时会启动应急平仓通道"),
    ("manual", "manual", "引擎没在运行：应急平仓通道需要在主机上手动启动"),
])
async def test_phase_available_and_manual_with_a_dead_engine_and_the_last_channel_shown(tmp_path, unit, phase, message):
    async with engine_app(tmp_path, unit=unit) as world:
        world.status(state="exited", reason="idle", exit_code=0, unacked_ops=["c-9"])
        view = (await world.state())["engine"]["rescue"]
        assert (view["engine_state"], view["phase"], view["message"]) == ("dead", phase, message)
        assert view["last"] == {"state": "exited", "reason": "idle", "exit_code": 0,
                                "heartbeat_ms": world.clock.now_ms() - 1000, "unacked_ops": ["c-9"]}
        assert view["pid"] is None and view["mode"] is None


# ================================================================ stage


class HeldSleep:
    """``RescueChannel`` 的 ``sleep``：每次进来都停住，等测试放行一次。"""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.proceed = asyncio.Event()

    async def __call__(self, seconds: float) -> None:
        self.entered.set()
        await self.proceed.wait()
        self.proceed.clear()

    def release(self) -> None:
        self.entered.clear()
        self.proceed.set()


async def test_stage_is_wait_engine_while_a_just_died_engine_is_waited_for(tmp_path):
    held = HeldSleep()
    async with engine_app(tmp_path, unit="manual", sleep=held) as world:
        world.kit.heartbeat(world.clock.now_ms())                    # 进程不在、心跳刚刚：「刚死」
        task = asyncio.ensure_future(world.channel.prepare(op_id="op-1", operator="alice", on_dead=lambda: None))
        await asyncio.wait_for(held.entered.wait(), 10)
        assert (await world.state())["engine"]["rescue"]["stage"] == "wait_engine"

        now = world.clock.now_ms()                                   # 引擎被服务管理器拉回来了
        world.kit.start(boot_id="boot-b", pid=ENGINE_PID, started_ms=now - 20_000, heartbeat_ms=now - 1_000)
        write_pointer(world.bridge, boot_id="boot-b", pid=ENGINE_PID, started_ms=now - 20_000)
        world.procs.add(ENGINE_PID, ENGINE_CMD)
        held.release()
        plan = await asyncio.wait_for(task, 10)

        assert plan.via == "engine" and world.channel.stage is None
        assert (await world.state())["engine"]["rescue"]["stage"] is None


async def test_stage_is_start_channel_while_waiting_for_a_starting_channel(tmp_path):
    held = HeldSleep()
    async with engine_app(tmp_path, unit=UNIT, sleep=held) as world:
        world.procs.add(RESCUE_PID, RESCUE_CMD)
        world.status(state="starting", step="lock", loop_ms=None)
        task = asyncio.ensure_future(world.channel.prepare(op_id="op-2", operator="alice", on_dead=lambda: None))
        await asyncio.wait_for(held.entered.wait(), 10)
        view = (await world.state())["engine"]["rescue"]
        assert (view["stage"], view["phase"]) == ("start_channel", "starting")

        world.status()                                                # 通道就绪
        held.release()
        plan = await asyncio.wait_for(task, 10)

        assert (plan.via, plan.ok) == ("rescue", True) and world.channel.stage is None
        view = (await world.state())["engine"]["rescue"]
        assert (view["stage"], view["phase"]) == (None, "active")


# ================================================================ 视图出错不让 /state 失败


async def test_a_failing_view_still_gives_200_with_phase_unavailable(tmp_path, monkeypatch):
    async with engine_app(tmp_path, unit=UNIT) as world:
        async def broken(self):
            raise RuntimeError("坏了")

        monkeypatch.setattr(RescueChannel, "_view", broken)
        view = (await world.state())["engine"]["rescue"]
        assert list(view) == RESCUE_KEYS
        assert (view["phase"], view["message"], view["engine_state"]) == ("unavailable", "RuntimeError", "unknown")


async def test_even_a_raising_view_method_does_not_break_state(tmp_path, monkeypatch):
    async with engine_app(tmp_path, unit=UNIT) as world:
        async def raising(self):
            raise ValueError("更坏了")

        monkeypatch.setattr(RescueChannel, "view", raising)
        view = (await world.state())["engine"]["rescue"]
        assert list(view) == RESCUE_KEYS
        assert (view["phase"], view["message"]) == ("unavailable", "ValueError")


def test_the_assembled_channel_is_given_the_module_level_start_command(tmp_path):
    """装配层经模块名传 ``rescue.real_systemctl_run``（此刻是公共夹具换上的那个；不调用它）。"""
    bridge = tmp_path / "data" / "bit_multi"
    kit = make_engine(bridge)
    try:
        settings = load_settings({"DMR_ENV": "engine", "DMR_VAR_DIR": str(tmp_path / "var"),
                                  "DMR_BACKUP_DIR": str(tmp_path / "backup"), "DMR_ENGINE_RESCUE_UNIT": UNIT},
                                 webui_root=tmp_path / "webui")
        adapter = FakeAdapter()
        adapter.set_read("load_instruments", [make_instrument("EULUSDT")])
        kernel = build_kernel(settings, clock=ManualClock(NOW), adapter=adapter)
        assert kernel.engine.rescue._run is rescue.real_systemctl_run
    finally:
        kit.close()

"""引擎模式的装配和启动（``build_kernel(引擎模式的设置)`` → ``EngineKernel``）。

引擎模式下内核不下单：不装配协调者、登记簿、风控闸、对账、保护单管理、守护、模型 1、接管；只写桥接文件、只读引擎账本、
把操作换成指令。这里用假的适配层（不连 Binance）、名单替身、``ManualClock``；桥接目录和两个账本都在 ``tmp_path`` 里。
不起 uvicorn；要看调度器的用例才 ``run_jobs=True``。
"""
from __future__ import annotations

import asyncio
import dataclasses
import os
import threading
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from dmr_kernel.bridge import acquire_writer_lock, bridge_layout, command_op_id
from dmr_kernel.bridge.views import EngineModelInfo
from dmr_kernel.core import scheduler
from dmr_kernel.core.clock import ManualClock
from dmr_kernel.core.scheduler import (
    BRIDGE_WRITE_S,
    DRAIN_MARGIN_S,
    ENGINE_JOB_NAMES,
    ENGINE_WATCH_S,
    MAX_DRAIN_S,
    EngineKernel,
    Kernel,
    KernelError,
    build_kernel,
    refusal_reason,
)
from dmr_kernel.core.types import AlertLevel, Gate, Model, OperationStatus, OperationType, PositionSide, Suppression
from dmr_kernel.exchange.adapter import WriteCapability
from dmr_kernel.ledger.writer import WRITER_THREAD_NAME
from dmr_kernel.listsync import ListSync
from dmr_kernel.listsync.sync import ListMember, ListView
from dmr_kernel.ops import close_all as close_all_module
from dmr_kernel.ops.close_all import EngineCloseAll
from dmr_kernel.ops.common import EngineTasks
from dmr_kernel.ops.switch import EngineSwitch
from dmr_kernel.settings import Settings, load_settings
from tests.support.fake_adapter import FakeAdapter
from tests.unit.bridge.bridge_kit import T0, make_bridge_dirs, make_engine, read_json, write_json
from tests.unit.listsync.listsync_world import make_instrument

NOW = T0 + 5000                     # 2026-12-02T20:00:05Z
TODAY = "2026-12-02"
SYMBOLS = ("EULUSDT", "ZKUSDT", "TIAUSDT")
UNASSEMBLED = ("stream", "registry", "intents", "orders", "ingest", "riskgate", "limits", "coordinator", "reconciler",
               "protection", "legacy", "guard")


# ---------------------------------------------------------------- 帮手


def engine_settings(tmp_path: Path, **env: str) -> Settings:
    values = {"DMR_ENV": "engine", "DMR_VAR_DIR": str(tmp_path / "var"), "DMR_BACKUP_DIR": str(tmp_path / "backup"),
              "DMR_BRIDGE_DIR": str(tmp_path / "bridge")}
    values.update(env)
    return load_settings(values, webui_root=tmp_path / "webui")


def fake_adapter(*symbols: str) -> FakeAdapter:
    """不连任何东西的适配层；合约清单读得到（名单判定要它）。"""
    adapter = FakeAdapter()
    adapter.set_read("load_instruments", [make_instrument(symbol) for symbol in (symbols or SYMBOLS)])
    return adapter


def build(tmp_path: Path, clock: ManualClock, *, listsync: Any = None, adapter: Any = None,
          settings: Settings | None = None) -> EngineKernel:
    return build_kernel(settings or engine_settings(tmp_path), clock=clock,
                        adapter=adapter if adapter is not None else fake_adapter(), listsync=listsync)


@asynccontextmanager
async def started(tmp_path: Path, clock: ManualClock, *, run_jobs: bool = False, **kwargs: Any):
    kernel = build(tmp_path, clock, **kwargs)
    try:
        await kernel.start(serve_http=False, run_jobs=run_jobs)
        yield kernel
    finally:
        await kernel.stop()


def member(symbol: str, *, first_ms: int = T0 - 3_600_000, score: str = "80") -> ListMember:
    return ListMember(symbol=symbol, direction=PositionSide.LONG, score=Decimal(score), first_selected_ms=first_ms,
                      raw_code=symbol)


NOT_FETCHED = ListView(False, "尚未拉取名单", None, None, None, None, None, (), ())


def list_view(*symbols: str, valid: bool = True, reason: str = "", snapshot_id: int = 1) -> ListView:
    """名单同步手里有一份已采用的快照（今天的、半小时后过期）；``valid``、``reason`` 是最近一次拉取的结果。"""
    return ListView(valid, reason, snapshot_id, NOW, NOW + 1_800_000, TODAY, "ok",
                    tuple(member(symbol) for symbol in (symbols or ("EULUSDT",))), ())


class ListStub:
    """名单同步的替身：每 ``poll()`` 一次换成下一份视图。不发事件，所以写入器不会被它触发。"""

    def __init__(self, *views: ListView, order: list[str] | None = None) -> None:
        self.views = list(views)
        self.view = NOT_FETCHED
        self.order = order
        self.polls = 0
        self.closed = False

    def current(self) -> ListView:
        return self.view

    async def poll(self) -> ListView:
        self.polls += 1
        if self.order is not None:
            self.order.append("poll")
        if self.views:
            self.view = self.views.pop(0)
        return self.view

    async def close(self) -> None:
        self.closed = True


def writer_threads() -> int:
    return sum(1 for thread in threading.enumerate() if thread.name == WRITER_THREAD_NAME and thread.is_alive())


def record_alerts(kernel: EngineKernel) -> list[tuple[AlertLevel, str, str, str | None]]:
    """记下内核发的告警（照常转给真的告警器）。"""
    seen: list[tuple[AlertLevel, str, str, str | None]] = []
    original = kernel.notifier.raise_alert

    def raise_alert(level, kind, message, *, dedupe_key=None):
        seen.append((level, kind, message, dedupe_key))
        original(level, kind, message, dedupe_key=dedupe_key)

    kernel.notifier.raise_alert = raise_alert
    return seen


def mark(obj: Any, name: str, order: list[str], label: str) -> None:
    """在 ``obj.name``（协程方法）开始执行时往 ``order`` 里记一笔，调用照常转给原方法。"""
    original = getattr(obj, name)

    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        order.append(label)
        return await original(*args, **kwargs)

    setattr(obj, name, wrapper)


def write_ack(tmp_path: Path, op_id: str, status: str, *, kind: str, reason: str | None = None,
              per_position: list[dict] | None = None, warnings: list[str] | None = None) -> str:
    """引擎写的回执文件 ``control/acks/<指令里的操作号>.json``。返回指令里的操作号。"""
    cid = command_op_id(op_id)
    write_json(tmp_path / "bridge" / "control" / "acks" / f"{cid}.json", {
        "op_id": cid, "kind": kind, "status": status, "reason": reason, "per_position": per_position or [],
        "warnings": warnings or [], "finished_ms": NOW - 1000, "mode": "dry"})
    return cid


async def begin(kernel: EngineKernel, op_id: str, op_type: OperationType, *, scope: str | None = None) -> None:
    """登记一个进行中的操作，然后把时钟拨过 1 毫秒：之后的 ``start()`` 因此晚于它（上一个内核进程留下的操作就是这样）。"""
    await kernel.operations.begin(op_id, op_type, operator="alice", session_id=7, scope=scope, state_version=1,
                                  params={})
    kernel.clock.advance(1)


def write_command(tmp_path: Path, op_id: str, *, kind: str, expires_ms: int, seq: int = 1, done: bool = False,
                  symbol: str | None = "EULUSDT", side: str | None = "long") -> str:
    """内核写的指令文件 ``control/commands/<序号>-<指令里的操作号>.json``（``done=True`` 放进归档目录）。返回指令里的操作号。"""
    cid = command_op_id(op_id)
    directory = tmp_path / "bridge" / "control" / "commands"
    write_json((directory / "done" if done else directory) / f"{seq:06d}-{cid}.json", {
        "op_id": cid, "kind": kind, "symbol": symbol, "side": side, "fraction": None, "model": None,
        "operator": "alice", "created_ms": expires_ms - 55_000, "expires_ms": expires_ms})
    return cid


COMMON_KEYS = {"engine", "command_op_id", "kind", "ack_status", "reason", "warnings", "mode", "finished_ms",
               "waited_ms", "message", "engine_link", "engine_link_reason"}


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock(NOW)


# ---------------------------------------------------------------- 模式开关（J1、J2）


def test_engine_is_an_accepted_environment_and_the_refusal_text_is_unchanged(tmp_path):
    assert refusal_reason(engine_settings(tmp_path)) is None
    assert refusal_reason(engine_settings(tmp_path, DMR_ENV="standin")) is None
    refused = refusal_reason(engine_settings(tmp_path, DMR_ENV="testnet"))
    assert refused == ("本轮只能在替身环境（DMR_ENV=standin）下运行内核，当前环境是 testnet："
                       "Binance 私有接口要在接入 Demo Trading 时实现，在那之前拒绝启动")


async def test_build_returns_an_engine_kernel_without_the_kernels_own_trading_parts(tmp_path, clock, monkeypatch):
    created: list[str] = []

    class Counting(WriteCapability):
        __slots__ = ()

        def __init__(self, owner: str):
            super().__init__(owner)
            created.append(owner)

    def no_coordinator(*args: Any, **kwargs: Any):
        raise AssertionError("引擎模式不应当构造协调者")

    monkeypatch.setattr(scheduler, "WriteCapability", Counting)
    monkeypatch.setattr(scheduler, "Coordinator", no_coordinator)
    kernel = build(tmp_path, clock)
    try:
        assert isinstance(kernel, EngineKernel) and isinstance(kernel, Kernel)
        for name in UNASSEMBLED:                                   # 未装配的 12 个字段
            assert getattr(kernel, name) is None, name
        assert kernel.m1 is None and kernel.takeover is None and kernel.takeover_ops is None
        assert kernel.listsync is None and kernel.recovery_result is None and kernel.scheduler is None
        assert created == []                                       # 没有任何写权限令牌
        assert set(kernel.jobs) == set(ENGINE_JOB_NAMES) and len(kernel.jobs) == len(ENGINE_JOB_NAMES)
        assert set(kernel.models) == {Model.M1, Model.M2, Model.M3}
        assert all(isinstance(info, EngineModelInfo) for info in kernel.models.values())
        assert isinstance(kernel.close_all, EngineCloseAll) and isinstance(kernel.switch, EngineSwitch)
        assert isinstance(kernel.engine_tasks, EngineTasks)
        assert kernel.writer_lock.held
        assert kernel.engine.kernel_boot_id.startswith("k") and not kernel.engine.kernel_boot_id.startswith("stub-")
        assert kernel.engine.layout == bridge_layout(tmp_path / "bridge")
        assert kernel.engine.writer.boot_guard == kernel.engine.watch.boot_changed
        assert kernel.engine.lists is kernel.engine.writer._watchlist        # 名单判定只有一个对象
        assert not kernel.ledger.closed
        # 只构造，不启动：桥接文件还没写，适配层一个请求都没收到
        assert not (tmp_path / "bridge" / "control" / "settings.json").exists()
        assert kernel.adapter.read_calls == []
    finally:
        await kernel.stop()


async def test_the_app_carries_the_engine_and_none_of_the_kernel_side_services(tmp_path, clock):
    kernel = build(tmp_path, clock)
    try:
        state = kernel.app.state
        assert state.engine is kernel.engine
        assert not hasattr(state, "m1") and not hasattr(state, "takeover_ops")
        assert state.candles is kernel.candles and state.config_ops is kernel.config_ops
        deps = state.ops_services.deps
        assert deps.engine is kernel.engine and deps.engine_tasks is kernel.engine_tasks
        assert deps.registry is None and deps.coordinator is None and deps.orders is None
        assert deps.adapter is kernel.adapter and deps.rules is kernel.rules
        assert state.bulk_ops.close_all is kernel.close_all and state.bulk_ops.switch is kernel.switch
        ctx = state.ctx
        assert ctx.registry is None and ctx.riskgate is None and ctx.limits is None
        assert ctx.models is kernel.models and ctx.list_view() is None
    finally:
        await kernel.stop()


async def test_the_default_adapter_is_the_public_binance_adapter_without_any_capability(tmp_path, clock, monkeypatch):
    import dmr_kernel.exchange.binance as binance_module

    made: list[tuple[tuple, dict]] = []

    class Public(FakeAdapter):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            made.append((args, kwargs))
            super().__init__()

    monkeypatch.setattr(binance_module, "BinanceAdapter", Public)
    kernel = build_kernel(engine_settings(tmp_path), clock=clock, listsync=None)
    try:
        assert made == [((), {})]                                  # 不带任何参数：没有写权限令牌、没有密钥
        assert isinstance(kernel.adapter, Public)
    finally:
        await kernel.stop()


async def test_a_list_sync_object_adds_the_list_job_and_feeds_the_single_watchlist_source(tmp_path, clock):
    stub = ListStub()
    kernel = build(tmp_path, clock, listsync=stub)
    try:
        assert kernel.listsync is stub
        assert set(kernel.jobs) == set(ENGINE_JOB_NAMES) | {"list_poll"}
        assert kernel.app.state.ctx.list_view() is NOT_FETCHED
        content, view = kernel.engine.lists.observe()
        assert view is NOT_FETCHED and content["valid"] is False and content["reason"] == "尚未拉取名单"
    finally:
        await kernel.stop()


async def test_the_production_build_creates_the_real_list_sync_on_the_configured_url(tmp_path, clock):
    settings = engine_settings(tmp_path)
    kernel = build_kernel(settings, clock=clock, adapter=fake_adapter())      # 没有传 listsync：生产路径（"auto"）
    try:
        assert isinstance(kernel.listsync, ListSync)
        assert kernel.listsync._url == settings.list_url == "http://127.0.0.1:18080/api/v1/onlycoin/live"
        assert "list_poll" in kernel.jobs
        content, view = kernel.engine.lists.observe()               # 名单判定取的就是它的当前视图
        assert view == kernel.listsync.current() and content["reason"] == "尚未拉取名单"
    finally:
        await kernel.stop()


async def test_the_default_mode_build_is_not_affected_by_the_new_adapter_parameter(tmp_path, clock):
    """缺省模式（替身环境）：``adapter`` 参数不起作用，造出来的是原来的 ``Kernel``，交易部件照常装配。"""
    from dmr_kernel.exchange.standin import StandinAdapter
    from tests.support.kernel import FakeRecovery, make_settings, make_standin_world

    standin = make_standin_world(clock=clock)
    ignored = fake_adapter()
    kernel = build_kernel(make_settings(tmp_path), clock=clock, transport=standin.new_transport(),
                          recovery_factory=FakeRecovery(), adapter=ignored)
    try:
        assert type(kernel) is Kernel and not isinstance(kernel, EngineKernel)
        assert isinstance(kernel.adapter, StandinAdapter) and kernel.adapter is not ignored
        assert kernel.coordinator is not None and kernel.registry is not None and kernel.m1 is not None
        assert not hasattr(kernel.app.state, "engine")
        assert kernel.app.state.ops_services.deps.engine is None
        assert kernel.app.state.ops_services.deps.engine_tasks is None
        assert not (tmp_path / "bridge").exists()
    finally:
        await kernel.stop()


# ---------------------------------------------------------------- 装配前的检查（桥接目录、写入锁、替身内核）


async def test_a_missing_or_relative_bridge_dir_is_refused_before_anything_is_created(tmp_path, clock):
    threads = writer_threads()
    for bridge_dir in (None, Path("relative/bridge")):
        settings = dataclasses.replace(engine_settings(tmp_path), bridge_dir=bridge_dir)
        with pytest.raises(KernelError, match="引擎模式需要桥接目录（DMR_BRIDGE_DIR）"):
            build(tmp_path, clock, settings=settings)
    assert not (tmp_path / "var").exists() and writer_threads() == threads


async def test_a_bridge_path_that_is_not_a_usable_directory_is_refused(tmp_path, clock):
    (tmp_path / "bridge").write_text("不是目录", encoding="utf-8")
    with pytest.raises(KernelError, match="桥接目录不可用") as info:
        build(tmp_path, clock)
    assert str(tmp_path / "bridge") in str(info.value)
    assert not (tmp_path / "var").exists()

    blocked = tmp_path / "blocked"
    (blocked / "control").mkdir(parents=True)
    (blocked / "control" / "commands").write_text("占着名字的文件", encoding="utf-8")     # 子目录建不出来
    with pytest.raises(KernelError, match="桥接目录不可用"):
        build(tmp_path, clock, settings=engine_settings(tmp_path, DMR_BRIDGE_DIR=str(blocked)))
    assert not (tmp_path / "var").exists()


async def test_the_bridge_directories_are_created_when_absent(tmp_path, clock):
    kernel = build(tmp_path, clock)
    try:
        layout = kernel.engine.layout
        assert layout.control.is_dir() and layout.commands.is_dir() and layout.acks.is_dir()
        assert layout.writer_lock.exists()
    finally:
        await kernel.stop()


async def test_build_is_refused_while_another_kernel_holds_the_writer_lock(tmp_path, clock):
    make_bridge_dirs(tmp_path / "bridge")
    held = acquire_writer_lock(bridge_layout(tmp_path / "bridge"))          # 另一个内核占着
    threads = writer_threads()
    try:
        with pytest.raises(KernelError, match="另一个内核正在往这个桥接目录写设置"):
            build(tmp_path, clock)
        assert not (tmp_path / "var").exists() and writer_threads() == threads    # 账本没有打开
    finally:
        held.release()
    kernel = build(tmp_path, clock)                                          # 放开之后就能建
    await kernel.stop()


async def test_build_is_refused_while_a_fresh_stub_kernel_settings_file_is_present(tmp_path, clock):
    bridge = make_bridge_dirs(tmp_path / "bridge")
    settings_file = bridge / "control" / "settings.json"
    write_json(settings_file, {"written_ms": NOW - 29_000, "settings_version": 3, "gate": "stopped",
                               "kernel_boot_id": "stub-1234"})
    with pytest.raises(KernelError, match="替身内核（control_stub）正在往这个桥接目录写设置，先把它停掉"):
        build(tmp_path, clock)
    assert not (tmp_path / "var").exists()
    acquire_writer_lock(bridge_layout(bridge)).release()                     # 拒绝之后写入锁已经放开

    clock.advance(1_000)                                                     # 文件已经 30 秒没更新：替身停了
    kernel = build(tmp_path, clock)
    await kernel.stop()


@pytest.mark.parametrize("content", [
    {"written_ms": NOW - 1000, "kernel_boot_id": "k" + "ab" * 16},           # 别的内核留下的新鲜文件：由写入锁管，不在这里拒绝
    {"written_ms": "很久以前", "kernel_boot_id": "stub-1"},                   # 时间读不懂
    ["不是对象"],
])
async def test_other_settings_files_do_not_block_the_build(tmp_path, clock, content):
    bridge = make_bridge_dirs(tmp_path / "bridge")
    write_json(bridge / "control" / "settings.json", content)
    kernel = build(tmp_path, clock)
    await kernel.stop()


async def test_a_failure_in_the_middle_of_the_build_releases_the_lock_and_closes_the_ledger(tmp_path, clock,
                                                                                         monkeypatch):
    threads = writer_threads()

    def broken(*args: Any, **kwargs: Any):
        raise RuntimeError("装配到一半出错")

    with monkeypatch.context() as patch:
        patch.setattr(scheduler, "_assemble_engine", broken)
        with pytest.raises(RuntimeError, match="装配到一半出错"):
            build(tmp_path, clock)
    assert (tmp_path / "var" / "kernel" / "ledger.sqlite").exists()          # 账本打开过
    assert writer_threads() == threads                                       # 并且已经关掉
    kernel = build(tmp_path, clock)                                          # 同一个目录能立刻再建一次
    try:
        assert kernel.writer_lock.held and not kernel.ledger.closed
    finally:
        await kernel.stop()


async def test_a_failure_while_opening_the_ledger_releases_the_lock(tmp_path, clock, monkeypatch):
    def broken(*args: Any, **kwargs: Any):
        raise OSError("磁盘满了")

    with monkeypatch.context() as patch:
        patch.setattr(scheduler.Ledger, "open", broken)
        with pytest.raises(OSError, match="磁盘满了"):
            build(tmp_path, clock)
    acquire_writer_lock(bridge_layout(tmp_path / "bridge")).release()


# ---------------------------------------------------------------- 启动


async def test_start_leaves_the_gate_stopped_and_writes_both_bridge_files(tmp_path, clock):
    async with started(tmp_path, clock, listsync=ListStub()) as kernel:
        assert kernel.modelstate.current().gate is Gate.STOPPED
        control = tmp_path / "bridge" / "control"
        settings, watchlist = read_json(control / "settings.json"), read_json(control / "watchlist.json")
        assert len(settings) == 17                                              # 第二阶段 §2.1：13 + 4
        assert settings["gate"] == "stopped" and settings["live_confirm"] is False and settings["model"] == "m1"
        assert settings["kernel_boot_id"] == kernel.engine.kernel_boot_id
        assert settings["written_ms"] == NOW
        assert watchlist["valid"] is False and watchlist["members"] == []      # 名单还没有拉取
        status = kernel.engine.writer.status
        assert status["settings_written"] is True and status["watchlist_written"] is True
        assert kernel.engine.watch.link == "missing"                           # 引擎没在运行：不算启动失败
        assert kernel.rules.all()                                              # 合约清单已经读到
        assert close_all_module._installed is kernel.close_all
        assert repr(kernel).startswith("Kernel(phase='running'")


async def test_start_applies_the_configuration_like_the_parent(tmp_path, clock):
    kernel = build(tmp_path, clock)
    try:
        assert kernel.lifecycle.shutdown_drain_s == MAX_DRAIN_S + DRAIN_MARGIN_S     # 构造时的缺省值
        await kernel.start(serve_http=False, run_jobs=False)
        # 配置项 shutdown_drain_s 的缺省是 10 秒：_apply_config() 被调过，排空时限才会变成 10 + 余量
        assert kernel._drain_seconds() == 10.0
        assert kernel.lifecycle.shutdown_drain_s == kernel._drain_seconds() + DRAIN_MARGIN_S
    finally:
        await kernel.stop()


async def test_the_watch_makes_its_first_check_before_the_control_interface_opens(tmp_path, clock):
    kernel = build(tmp_path, clock)
    order: list[str] = []

    async def fake_http() -> None:
        order.append("http")                       # 不起 uvicorn：只记下「控制接口在这一刻开始受理」

    mark(kernel.engine.writer, "start", order, "writer.start")
    mark(kernel, "_refresh_rules_at_start", order, "rules")
    mark(kernel.engine.watch, "start", order, "watch.start")
    mark(kernel, "_close_interrupted_operations", order, "close_interrupted")
    kernel._start_http = fake_http
    try:
        await kernel.start(serve_http=True, run_jobs=False)
        assert order == ["writer.start", "rules", "watch.start", "http", "close_interrupted"]
    finally:
        await kernel.stop()


async def test_the_watch_baseline_is_taken_at_start_when_an_engine_is_running(tmp_path, clock):
    engine_ledger = make_engine(tmp_path / "bridge", boot_id="boot-a", heartbeat_ms=NOW)
    try:
        async with started(tmp_path, clock) as kernel:
            assert kernel.engine.watch.known_boot_id == "boot-a"
            assert kernel.engine.watch.link == "ok"
    finally:
        engine_ledger.close()


async def test_start_is_refused_when_the_active_model_is_m3(tmp_path, clock):
    seed = build(tmp_path, clock)
    try:
        snap = await seed.modelstate.load()
        await seed.modelstate.set_active_model(Model.M3, expected_version=snap.version, operator="test", op_id="seed")
    finally:
        await seed.stop()

    kernel = build(tmp_path, clock)
    try:
        with pytest.raises(KernelError, match="引擎模式只支持模型一、模型二；账本里的生效模型是 m3"):
            await kernel.start(serve_http=False, run_jobs=False)
        assert not (tmp_path / "bridge" / "control" / "settings.json").exists()   # 还没走到写设置那一步
    finally:
        await kernel.stop()
    assert not kernel.writer_lock.held


async def test_start_is_refused_when_the_ledger_carries_a_suppression(tmp_path, clock):
    seed = build(tmp_path, clock)
    try:
        await seed.modelstate.load()
        await seed.modelstate.add_suppression(Suppression.RECONCILE_MISMATCH, reason="别的环境留下的")
    finally:
        await seed.stop()

    kernel = build(tmp_path, clock)
    try:
        with pytest.raises(KernelError) as info:
            await kernel.start(serve_http=False, run_jobs=False)
        text = str(info.value)
        assert text.startswith("账本里留有抑制原因（") and "对账不一致" in text
        assert "这是别的环境用过的账本" in text and "请换一个全新的数据目录" in text
        assert not (tmp_path / "bridge" / "control" / "settings.json").exists()
    finally:
        await kernel.stop()


async def test_a_started_kernel_cannot_be_started_twice(tmp_path, clock):
    async with started(tmp_path, clock) as kernel:
        with pytest.raises(RuntimeError, match="已经启动过"):
            await kernel.start(serve_http=False, run_jobs=False)
    with pytest.raises(RuntimeError, match="已经停止"):
        await kernel.start(serve_http=False, run_jobs=False)


async def test_the_assembled_app_routes_start_stop_and_previews_through_the_engine(tmp_path, clock):
    """装配的接线：控制接口上的启动、停止、一键全平预览、单仓操作的持仓查找，走的都是引擎分支。"""
    import httpx

    engine_ledger = make_engine(tmp_path / "bridge", boot_id="boot-a", heartbeat_ms=NOW)
    engine_ledger.add_position("EUL/USDT", "long")
    settings_file = tmp_path / "bridge" / "control" / "settings.json"
    try:
        async with started(tmp_path, clock) as kernel:
            headers = {"Authorization": f"Bearer {kernel.app.state.ctx.local_token}"}
            async with kernel.app.router.lifespan_context(kernel.app):
                transport = httpx.ASGITransport(app=kernel.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://kernel.test/api/v1",
                                             headers=headers) as client:
                    version = kernel.modelstate.current().version
                    answer = await client.post("/ops/start", json={"op_id": "op-start", "model_version": version})
                    assert answer.status_code == 200, answer.text
                    body = answer.json()
                    assert body["status"] == "succeeded" and body["result"]["gate"] == "running"
                    assert [check["name"] for check in body["result"]["checks"]] == [
                        "engine_ledger", "engine_heartbeat", "engine_selfcheck", "engine_model", "engine_armed",
                        "bridge_write"]
                    assert kernel.modelstate.current().gate is Gate.RUNNING
                    assert read_json(settings_file)["gate"] == "running"
                    assert kernel.engine.watch.known_boot_id == "boot-a"

                    preview = await client.post("/ops/close_all/preview", json={"scope": "all_managed"})
                    assert preview.status_code == 200, preview.text
                    assert [item["symbol"] for item in preview.json()["included"]] == ["EULUSDT"]

                    unknown = await client.post("/ops/close_one", json={"op_id": "op-close", "position_id": 1,
                                                                        "position_version": 1})
                    assert unknown.status_code == 404                  # 引擎账本读得到，但没有这个编号

                    version = kernel.modelstate.current().version
                    answer = await client.post("/ops/stop", json={"op_id": "op-stop", "model_version": version})
                    assert answer.status_code == 200, answer.text
                    assert answer.json()["status"] == "succeeded" and answer.json()["result"]["gate"] == "stopped"
                    assert kernel.modelstate.current().gate is Gate.STOPPED
                    assert read_json(settings_file)["gate"] == "stopped"

                    recover = await client.post("/ops/recover", json={"op_id": "op-recover"})
                    assert recover.status_code == 409                  # 引擎模式没有「恢复中」
            commands = tmp_path / "bridge" / "control" / "commands"
            assert [name for name in os.listdir(commands) if name.endswith(".json")] == []   # 启动、停止不写指令
    finally:
        engine_ledger.close()


# ---------------------------------------------------------------- 作业


async def test_the_scheduler_holds_exactly_the_engine_jobs(tmp_path, clock):
    async with started(tmp_path, clock, run_jobs=True) as kernel:
        assert {job.id for job in kernel.scheduler.get_jobs()} == set(ENGINE_JOB_NAMES)
        seconds = {job.id: job.trigger.interval.total_seconds() for job in kernel.scheduler.get_jobs()
                   if hasattr(job.trigger, "interval")}
        assert seconds == {"heartbeat": 30, "seat_expiry": 5, "server_time": 60, "rules_refresh": 3600,
                           "ledger_backup": 3600, "ledger_checkpoint": 3600, "bridge_write": BRIDGE_WRITE_S,
                           "engine_watch": ENGINE_WATCH_S,
                           "engine_ledger_backup": 3600}                         # 第二阶段 K-8
        assert BRIDGE_WRITE_S == 10 and ENGINE_WATCH_S == 10
        assert (tmp_path / "var" / "kernel" / "heartbeat.json").exists()       # 第一次心跳马上写


async def test_the_list_job_is_scheduled_with_an_immediate_first_run_when_list_sync_is_present(tmp_path, clock):
    async with started(tmp_path, clock, run_jobs=True, listsync=ListStub()) as kernel:
        ids = {job.id for job in kernel.scheduler.get_jobs()}
        assert ids == set(ENGINE_JOB_NAMES) | {"list_poll", "list_poll_first"}
        assert kernel.scheduler.get_job("list_poll").trigger.interval.total_seconds() == 60


async def test_changing_a_timeframe_reschedules_both_bar_jobs(tmp_path, clock):
    async with started(tmp_path, clock, run_jobs=True) as kernel:
        def triggers() -> dict[str, tuple[str, int]]:
            return {name: (kernel.scheduler.get_job(name).trigger.timeframe,
                           kernel.scheduler.get_job(name).trigger.delay_s)
                    for name in ("bar_close_short", "bar_close_long")}

        await kernel.config.set("timeframe_short", "15m", operator="test")
        await kernel.config.set("timeframe_long", "1h", operator="test")
        await kernel.bus.drain(5.0)
        assert triggers() == {"bar_close_short": ("15m", 3), "bar_close_long": ("1h", 3)}
        await kernel.config.set("timeframe_long", "2h", operator="test")
        await kernel.bus.drain(5.0)
        assert triggers() == {"bar_close_short": ("15m", 3), "bar_close_long": ("2h", 3)}
        await kernel.config.set("timeframe_short", "30m", operator="test")
        await kernel.bus.drain(5.0)
        assert triggers() == {"bar_close_short": ("30m", 3), "bar_close_long": ("2h", 3)}
        await kernel.config.set("kline_delay_s", 7, operator="test")
        await kernel.bus.drain(5.0)
        assert triggers() == {"bar_close_short": ("30m", 7), "bar_close_long": ("2h", 7)}

        before = {name: kernel.scheduler.get_job(name).trigger for name in ("bar_close_short", "bar_close_long")}
        await kernel.config.set("max_symbols", 12, operator="test")           # 别的配置项：不重排
        await kernel.bus.drain(5.0)
        assert all(kernel.scheduler.get_job(name).trigger is trigger for name, trigger in before.items())


async def test_the_bridge_and_watch_jobs_call_the_writer_and_the_watch(tmp_path, clock):
    async with started(tmp_path, clock) as kernel:
        order: list[str] = []
        mark(kernel.engine.writer, "tick", order, "writer.tick")
        mark(kernel.engine.watch, "tick", order, "watch.tick")
        clock.advance(10_000)
        await kernel.jobs["bridge_write"]()
        await kernel.jobs["engine_watch"]()
        assert order == ["writer.tick", "watch.tick"]
        assert read_json(tmp_path / "bridge" / "control" / "settings.json")["written_ms"] == NOW + 10_000


async def test_every_list_poll_is_followed_at_once_by_one_observation(tmp_path, clock):
    order: list[str] = []
    stub = ListStub(list_view(), list_view(), order=order)
    async with started(tmp_path, clock, listsync=stub) as kernel:
        lists = kernel.engine.lists
        observe = lists.observe

        def observing():
            order.append("observe")
            return observe()

        lists.observe = observing
        await kernel.jobs["list_poll"]()
        await kernel.jobs["list_poll"]()
        assert order == ["poll", "observe", "poll", "observe"]


async def test_no_poll_result_is_missed_so_a_voided_list_stays_invalid(tmp_path, clock):
    """采用 → 平台说无效 → 接口不可达：每次只跑一遍名单作业，中间不触发写入、不发请求。
    最后一次的原因是临时故障，只看它的话名单会被判回有效；作业每次拉取后都让名单判定看了一眼，所以仍然无效。"""
    stub = ListStub(list_view(), list_view(valid=False, reason="接口返回 valid=false"),
                    list_view(valid=False, reason="接口不可达：ConnectionRefusedError"))
    async with started(tmp_path, clock, listsync=stub) as kernel:
        lists = kernel.engine.lists
        await kernel.jobs["list_poll"]()
        assert lists.voided is None
        await kernel.jobs["list_poll"]()
        assert lists.voided == (1, "接口返回 valid=false")
        await kernel.jobs["list_poll"]()
        assert stub.polls == 3
        content, view = await kernel.engine.watchlist()
        assert view.reason.startswith("接口不可达")
        assert content["valid"] is False
        assert "valid=false" in content["reason"] and "最近一次：接口不可达" in content["reason"]


async def test_without_the_observation_in_the_job_the_same_sequence_would_look_valid(tmp_path, clock):
    """对照：同样的三次拉取，如果不经名单作业（没有人在中间看），最后会被判成有效。说明上一条测的确实是作业里的那一句。"""
    stub = ListStub(list_view(), list_view(valid=False, reason="接口返回 valid=false"),
                    list_view(valid=False, reason="接口不可达：ConnectionRefusedError"))
    async with started(tmp_path, clock, listsync=stub) as kernel:
        for _ in range(3):
            await stub.poll()
        content, _view = await kernel.engine.watchlist()
        assert content["valid"] is True


async def test_an_error_in_the_observation_does_not_break_the_list_job(tmp_path, clock):
    stub = ListStub(list_view())
    async with started(tmp_path, clock, listsync=stub) as kernel:
        def broken():
            raise RuntimeError("名单判定出错")

        kernel.engine.lists.observe = broken
        await kernel.jobs["list_poll"]()            # 不抛
        assert stub.polls == 1


async def test_monitored_symbols_are_the_list_members_plus_the_engine_positions(tmp_path, clock):
    engine_ledger = make_engine(tmp_path / "bridge", heartbeat_ms=NOW)
    try:
        engine_ledger.add_position("TIA/USDT", "short")
        stub = ListStub(list_view("ZKUSDT", "EULUSDT"))
        async with started(tmp_path, clock, listsync=stub) as kernel:
            assert await kernel.monitored_symbols() == ["TIAUSDT"]             # 名单还没拉取：只有引擎持仓的币
            await kernel.jobs["list_poll"]()
            assert await kernel.monitored_symbols() == ["EULUSDT", "TIAUSDT", "ZKUSDT"]
            assert await kernel.tracked_symbols() == []
            seen: list[tuple] = []

            async def on_bar_close(timeframe, bar_open_ms, symbols):
                seen.append((timeframe, symbols))

            kernel.candles.on_bar_close = on_bar_close
            await kernel.jobs["bar_close_short"]()
            assert seen == [("30m", ["EULUSDT", "TIAUSDT", "ZKUSDT"])]
    finally:
        engine_ledger.close()


async def test_there_is_no_restart_recovery_in_engine_mode(tmp_path, clock):
    async with started(tmp_path, clock) as kernel:
        with pytest.raises(KernelError, match="引擎模式没有重启恢复"):
            await kernel.rerun_recovery()
        assert kernel.recovery_result is None


# ---------------------------------------------------------------- 关停


async def test_stop_releases_the_lock_and_cancels_the_tasks_waiting_for_acks(tmp_path, clock):
    stub = ListStub()
    kernel = build(tmp_path, clock, listsync=stub)
    await kernel.start(serve_http=False, run_jobs=True)
    cancelled: list[str] = []

    async def waiting() -> None:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.append("op-waiting")
            raise

    task = kernel.engine_tasks.spawn("op-waiting", waiting(), key="position:1")
    await asyncio.sleep(0)
    await kernel.stop()                                        # 不抛异常
    assert cancelled == ["op-waiting"] and task.cancelled()
    assert not kernel.writer_lock.held
    acquire_writer_lock(bridge_layout(tmp_path / "bridge")).release()        # 别的内核现在能拿到
    assert kernel.ledger.closed and stub.closed
    assert close_all_module._installed is None
    assert kernel.engine.writer._subscriptions == []
    assert not kernel.scheduler.running
    assert repr(kernel).startswith("Kernel(phase='stopped'")
    await kernel.stop()                                        # 可以重复调用


async def test_stop_does_not_write_a_last_settings_file(tmp_path, clock):
    kernel = build(tmp_path, clock)
    await kernel.start(serve_http=False, run_jobs=False)
    clock.advance(42_000)
    await kernel.stop()
    assert read_json(tmp_path / "bridge" / "control" / "settings.json")["written_ms"] == NOW


async def test_the_last_resort_closes_the_ledger_and_releases_the_lock(tmp_path, clock):
    kernel = build(tmp_path, clock)
    await kernel.start(serve_http=False, run_jobs=False)

    async def stuck() -> None:
        await asyncio.sleep(3600)

    kernel.lifecycle.shutdown = stuck                           # 关停卡住：到期限后只做最后两步
    kernel.stop_deadline_s = 0.05
    await kernel.stop()
    assert kernel.ledger.closed and not kernel.writer_lock.held
    # 没走完的部分手动收掉，免得留下后台任务
    await kernel.switch.stop()
    await kernel.notifier.stop()
    await kernel.bus.stop()
    close_all_module.install(None)


# ---------------------------------------------------------------- 上次没做完的操作


async def test_interrupted_command_operations_are_closed_by_their_acks(tmp_path, clock):
    kernel = build(tmp_path, clock)
    alerts = record_alerts(kernel)
    try:
        await begin(kernel, "op-close", OperationType.CLOSE_ONE, scope="position:11")
        await begin(kernel, "op-partial", OperationType.PARTIAL_CLOSE, scope="position:12")
        await begin(kernel, "op-refused", OperationType.CLOSE_ONE, scope="position:13")
        await begin(kernel, "op-noack", OperationType.CLOSE_ONE, scope="position:14")
        await begin(kernel, "op-start", OperationType.START, scope="m1")
        await begin(kernel, "op-stop", OperationType.STOP_AND_CLOSE_ALL)
        cid = write_ack(tmp_path, "op-close", "ok", kind="close_one", per_position=[
            {"symbol": "EULUSDT", "side": "long", "result": "closed", "order_id": "9", "reason": None,
             "remaining_amount": 0.0}])
        write_ack(tmp_path, "op-partial", "failed", kind="partial_close", reason="internal_error")
        write_ack(tmp_path, "op-refused", "refused", kind="close_one", reason="no_position")
        await kernel.start(serve_http=False, run_jobs=False)

        closed = await kernel.operations.get("op-close")
        assert closed.status is OperationStatus.SUCCEEDED
        assert COMMON_KEYS <= set(closed.result) and closed.result["recovered_after_restart"] is True
        assert closed.result["engine"] is True and closed.result["command_op_id"] == cid == "op-close"
        assert closed.result["kind"] == "close_one" and closed.result["ack_status"] == "ok"
        assert closed.result["message"] == "引擎已执行" and closed.result["mode"] == "dry"
        assert closed.result["finished_ms"] == NOW - 1000
        assert closed.result["engine_link"] == "missing" and closed.result["engine_link_reason"] == "pointer_missing"

        partial = await kernel.operations.get("op-partial")
        assert partial.status is OperationStatus.UNKNOWN                     # 结果不明的失败记成「结果未知」
        assert partial.result["kind"] == "partial_close" and partial.result["reason"] == "internal_error"
        assert partial.result["recovered_after_restart"] is True

        refused = await kernel.operations.get("op-refused")
        assert refused.status is OperationStatus.REJECTED
        assert refused.result["message"] == "引擎拒绝了这条指令：no_position"

        noack = await kernel.operations.get("op-noack")
        assert noack.status is OperationStatus.ABORTED
        assert noack.result == {
            "interrupted": True,
            "reason": "内核重启时这个操作还没做完；指令是否已被引擎执行，请看持仓页和引擎的回执",
            "op_type": "close_one", "command_op_id": "op-noack"}

        for op_id, op_type in (("op-start", "start"), ("op-stop", "stop_and_close_all")):
            record = await kernel.operations.get(op_id)
            assert record.status is OperationStatus.ABORTED
            assert record.result == {"interrupted": True, "reason": "内核重启时这个操作还没做完", "op_type": op_type}

        interrupted = [alert for alert in alerts if alert[1] == "operation_interrupted"]
        assert [(alert[0], alert[3]) for alert in interrupted] == [
            (AlertLevel.WARNING, "operation_interrupted:op-noack")]          # 只有写了指令而没有回执的那一个
        assert kernel.modelstate.current().active_model is Model.M1
    finally:
        await kernel.stop()


async def test_an_interrupted_close_all_keeps_the_converted_per_position_rows(tmp_path, clock):
    kernel = build(tmp_path, clock)
    try:
        await begin(kernel, "op-stop:ca", OperationType.CLOSE_ALL, scope="all_managed")      # 带冒号的子操作号
        cid = write_ack(tmp_path, "op-stop:ca", "partial", kind="close_all", reason="1 failed", per_position=[
            {"symbol": "EULUSDT", "side": "long", "result": "closed", "order_id": "31", "reason": None,
             "remaining_amount": 0.0},
            {"symbol": "ZKUSDT", "side": "short", "result": "already_flat", "order_id": None, "reason": None,
             "remaining_amount": None},
            {"symbol": "TIAUSDT", "side": None, "result": "failed", "order_id": None, "reason": "internal_error",
             "remaining_amount": None},
            {"symbol": "APRUSDT", "side": "long", "result": "skipped", "order_id": None, "reason": "no_engine_record",
             "remaining_amount": None}])
        assert cid.startswith("x-") and cid != "op-stop:ca"
        await kernel.start(serve_http=False, run_jobs=False)

        record = await kernel.operations.get("op-stop:ca")
        assert record.status is OperationStatus.PARTIAL
        rows = record.per_position
        assert [(row["symbol"], row["side"], row["result"]) for row in rows] == [
            ("EULUSDT", "LONG", "closed"), ("ZKUSDT", "SHORT", "closed_externally"), ("TIAUSDT", None, "failed"),
            ("APRUSDT", "LONG", "skipped")]
        assert all(row["position_id"] is None for row in rows)               # 没有预览时的持仓可对
        assert rows[2]["detail"] == "internal_error" and rows[0]["order_id"] == "31"
        assert record.result["per_position"] == rows and record.result["recovered_after_restart"] is True
        assert record.result["command_op_id"] == cid and record.result["kind"] == "close_all"
        assert record.result["message"] == "引擎只完成了一部分：1 failed"
    finally:
        await kernel.stop()


async def test_an_interrupted_switch_with_an_ok_ack_is_partial_when_the_kernel_model_was_not_changed(tmp_path, clock):
    engine_ledger = make_engine(tmp_path / "bridge", heartbeat_ms=NOW, model="m2")       # 引擎已经切到模型二
    kernel = build(tmp_path, clock)
    alerts = record_alerts(kernel)
    try:
        await begin(kernel, "op-switch", OperationType.SWITCH, scope="m2")
        cid = write_ack(tmp_path, "op-switch", "ok", kind="switch_model")
        await kernel.start(serve_http=False, run_jobs=False)

        record = await kernel.operations.get("op-switch")
        assert record.status is OperationStatus.PARTIAL
        result = record.result
        assert result["status"] == "partial" and result["recovered_after_restart"] is True
        assert result["active_model"] == "m1" and result["engine_model"] == "m2" and result["gate"] == "stopped"
        assert result["reason"] == ("引擎已切到 m2，内核重启时还没来得及改，仍是 m1。请在网页上再切一次到 m2")
        assert COMMON_KEYS <= set(result["engine"])
        assert result["engine"]["command_op_id"] == cid and result["engine"]["kind"] == "switch_model"
        assert result["engine"]["ack_status"] == "ok" and result["engine"]["engine_link"] == "ok"
        assert kernel.modelstate.current().active_model is Model.M1          # 不在这里改模型
        mismatch = [alert for alert in alerts if alert[1] == "engine_model_mismatch"]
        assert mismatch and mismatch[0][0] is AlertLevel.WARNING
        assert mismatch[0][3] == "engine_model_mismatch:m1:m2"
        assert "引擎的模型是 m2，内核的生效模型是 m1" in mismatch[0][2]
    finally:
        await kernel.stop()
        engine_ledger.close()


async def test_an_interrupted_switch_takes_the_engine_model_from_the_scope_when_the_ledger_is_unreadable(tmp_path,
                                                                                                         clock):
    kernel = build(tmp_path, clock)                              # 没有引擎账本
    try:
        await begin(kernel, "op-switch", OperationType.SWITCH, scope="m2")
        write_ack(tmp_path, "op-switch", "ok", kind="switch_model")
        await kernel.start(serve_http=False, run_jobs=False)

        record = await kernel.operations.get("op-switch")
        assert record.status is OperationStatus.PARTIAL
        assert record.result["engine_model"] == "m2" and record.result["active_model"] == "m1"
        assert record.result["engine"]["engine_link"] == "missing"
    finally:
        await kernel.stop()


async def test_an_interrupted_switch_is_succeeded_when_both_sides_already_agree(tmp_path, clock):
    """内核在改完生效模型之后、把操作记成终态之前退出：回执是 ok，两边的模型相同。"""
    engine_ledger = make_engine(tmp_path / "bridge", heartbeat_ms=NOW, model="m2")
    seed = build(tmp_path, clock)
    try:
        snap = await seed.modelstate.load()
        await seed.modelstate.set_active_model(Model.M2, expected_version=snap.version, operator="alice",
                                               op_id="op-switch")
        await begin(seed, "op-switch", OperationType.SWITCH, scope="m2")
    finally:
        await seed.stop()
    write_ack(tmp_path, "op-switch", "ok", kind="switch_model")

    kernel = build(tmp_path, clock)
    alerts = record_alerts(kernel)
    try:
        await kernel.start(serve_http=False, run_jobs=False)
        record = await kernel.operations.get("op-switch")
        assert record.status is OperationStatus.SUCCEEDED
        assert record.result["status"] == "succeeded" and record.result["recovered_after_restart"] is True
        assert record.result["active_model"] == "m2" and record.result["engine_model"] == "m2"
        assert [alert for alert in alerts if alert[1] == "engine_model_mismatch"] == []
    finally:
        await kernel.stop()
        engine_ledger.close()


async def test_an_interrupted_switch_without_an_ok_ack_records_both_models(tmp_path, clock):
    engine_ledger = make_engine(tmp_path / "bridge", heartbeat_ms=NOW, model="m1")
    kernel = build(tmp_path, clock)
    alerts = record_alerts(kernel)
    try:
        await begin(kernel, "op-refused", OperationType.SWITCH, scope="m2")
        await begin(kernel, "op-noack", OperationType.SWITCH, scope="m2")
        write_ack(tmp_path, "op-refused", "refused", kind="switch_model", reason="model_not_supported")
        await kernel.start(serve_http=False, run_jobs=False)

        refused = await kernel.operations.get("op-refused")
        assert refused.status is OperationStatus.REJECTED
        assert refused.result["status"] == "rejected" and refused.result["recovered_after_restart"] is True
        assert refused.result["active_model"] == "m1" and refused.result["engine_model"] == "m1"
        assert refused.result["engine"]["message"] == "引擎拒绝了这条指令：model_not_supported"

        noack = await kernel.operations.get("op-noack")
        assert noack.status is OperationStatus.ABORTED
        assert noack.result["interrupted"] is True and noack.result["command_op_id"] == "op-noack"
        assert noack.result["op_type"] == "switch"
        assert noack.result["active_model"] == "m1" and noack.result["engine_model"] == "m1"
        assert [alert[3] for alert in alerts if alert[1] == "operation_interrupted"] == [
            "operation_interrupted:op-noack"]
    finally:
        await kernel.stop()
        engine_ledger.close()


async def test_an_interrupted_operation_whose_command_is_still_pending_is_unknown_not_aborted(tmp_path, clock):
    """R26(a)：指令还在 ``control/commands/`` 里、没过期、没有回执：引擎可能照常执行，不能记成中断。"""
    kernel = build(tmp_path, clock)
    alerts = record_alerts(kernel)
    try:
        await begin(kernel, "op-wait", OperationType.PARTIAL_CLOSE, scope="position:11")
        await begin(kernel, "op-stop:ca", OperationType.CLOSE_ALL, scope="all_managed")
        await begin(kernel, "op-expired", OperationType.CLOSE_ONE, scope="position:12")
        await begin(kernel, "op-edge", OperationType.CLOSE_ONE, scope="position:13")
        await begin(kernel, "op-done", OperationType.CLOSE_ONE, scope="position:14")
        await begin(kernel, "op-acked", OperationType.CLOSE_ONE, scope="position:15")
        now = clock.now_ms()
        write_command(tmp_path, "op-wait", kind="partial_close", expires_ms=NOW + 40_000, seq=1)
        hashed = write_command(tmp_path, "op-stop:ca", kind="close_all", expires_ms=NOW + 100_000, seq=2,
                               symbol=None, side=None)
        write_command(tmp_path, "op-expired", kind="close_one", expires_ms=now - 1, seq=3)       # 已经过期
        write_command(tmp_path, "op-edge", kind="close_one", expires_ms=now, seq=4)              # 恰好到点：引擎还会执行
        write_command(tmp_path, "op-done", kind="close_one", expires_ms=NOW + 40_000, seq=5, done=True)
        write_command(tmp_path, "op-acked", kind="close_one", expires_ms=NOW + 40_000, seq=6)
        write_ack(tmp_path, "op-acked", "ok", kind="close_one")                                  # 回执写了，还没归档
        await kernel.start(serve_http=False, run_jobs=False)

        waiting = await kernel.operations.get("op-wait")
        assert waiting.status is OperationStatus.UNKNOWN
        assert waiting.result == {
            "interrupted": True,
            "reason": "指令还在等引擎处理，最晚 2026-12-02 20:00:45 UTC 过期；引擎可能照常执行，请先看持仓再决定是否重发",
            "op_type": "partial_close", "command_op_id": "op-wait", "expires_ms": NOW + 40_000}
        close_all = await kernel.operations.get("op-stop:ca")                # 带冒号的子操作号：按换算后的操作号找
        assert close_all.status is OperationStatus.UNKNOWN
        assert close_all.result["command_op_id"] == hashed and hashed.startswith("x-")
        assert "最晚 2026-12-02 20:01:45 UTC 过期" in close_all.result["reason"]
        assert (await kernel.operations.get("op-edge")).status is OperationStatus.UNKNOWN

        for op_id in ("op-expired", "op-done"):                              # 其余照旧：记中断并告警
            record = await kernel.operations.get(op_id)
            assert record.status is OperationStatus.ABORTED
            assert record.result == {
                "interrupted": True,
                "reason": "内核重启时这个操作还没做完；指令是否已被引擎执行，请看持仓页和引擎的回执",
                "op_type": "close_one", "command_op_id": op_id}
        assert (await kernel.operations.get("op-acked")).status is OperationStatus.SUCCEEDED     # 有回执：按回执
        assert sorted(alert[3] for alert in alerts if alert[1] == "operation_interrupted") == [
            "operation_interrupted:op-done", "operation_interrupted:op-expired"]

        # 登记成「等回执超时」：之后回执到了，监视发一条「晚到的回执」
        assert [alert for alert in alerts if alert[1] == "engine_late_ack"] == []
        write_ack(tmp_path, "op-wait", "ok", kind="partial_close")
        await kernel.engine.watch.tick()
        late = [alert for alert in alerts if alert[1] == "engine_late_ack"]
        assert [alert[3] for alert in late] == ["engine_late_ack:op-wait"] and "op-wait" in late[0][2]
        assert (await kernel.operations.get("op-wait")).status is OperationStatus.UNKNOWN        # 记录不再改
    finally:
        await kernel.stop()


async def test_an_interrupted_switch_whose_command_is_still_pending_is_unknown_with_both_models(tmp_path, clock):
    engine_ledger = make_engine(tmp_path / "bridge", heartbeat_ms=NOW, model="m1")
    kernel = build(tmp_path, clock)
    alerts = record_alerts(kernel)
    try:
        await begin(kernel, "op-switch", OperationType.SWITCH, scope="m2")
        write_command(tmp_path, "op-switch", kind="switch_model", expires_ms=NOW + 30_000, symbol=None, side=None)
        await kernel.start(serve_http=False, run_jobs=False)

        record = await kernel.operations.get("op-switch")
        assert record.status is OperationStatus.UNKNOWN
        assert record.result == {
            "interrupted": True,
            "reason": "指令还在等引擎处理，最晚 2026-12-02 20:00:35 UTC 过期；引擎可能照常执行，请先看持仓再决定是否重发",
            "op_type": "switch", "command_op_id": "op-switch", "expires_ms": NOW + 30_000,
            "active_model": "m1", "engine_model": "m1"}
        assert [alert for alert in alerts if alert[1] == "operation_interrupted"] == []
        assert kernel.modelstate.current().active_model is Model.M1
    finally:
        await kernel.stop()
        engine_ledger.close()


async def test_an_unreadable_command_directory_at_close_out_falls_back_to_aborted(tmp_path, clock, caplog):
    kernel = build(tmp_path, clock)
    try:
        await begin(kernel, "op-a", OperationType.CLOSE_ONE)
        write_command(tmp_path, "op-a", kind="close_one", expires_ms=NOW + 40_000)

        async def unreadable(**query):
            raise PermissionError(13, "Permission denied")

        kernel.engine.commands.pending = unreadable
        with caplog.at_level("ERROR", logger="dmr_kernel.core.scheduler"):
            await kernel.start(serve_http=False, run_jobs=False)

        record = await kernel.operations.get("op-a")
        assert record.status is OperationStatus.ABORTED                       # 查不了：照原来的办法记中断
        assert record.result["command_op_id"] == "op-a" and "expires_ms" not in record.result
        assert any("读指令目录出错" in item.getMessage() for item in caplog.records)
    finally:
        await kernel.stop()


async def test_operations_begun_after_this_start_began_are_left_alone(tmp_path, clock):
    """R29：控制接口打开之后、收尾之前受理的操作不是「上次没做完」的，它的后台任务还在跑。"""
    kernel = build(tmp_path, clock)
    alerts = record_alerts(kernel)
    try:
        await begin(kernel, "op-old", OperationType.CLOSE_ONE, scope="position:11")       # 上一个进程留下的
        await begin(kernel, "op-old-start", OperationType.START, scope="m1")
        boot_ms = clock.now_ms()
        watch_start = kernel.engine.watch.start

        async def start_then_accept() -> None:                                # 启动第 7 步之后：这次启动里受理的操作
            await watch_start()
            await kernel.operations.begin("op-same-ms", OperationType.CLOSE_ONE, operator="alice", session_id=7,
                                          scope="position:12", state_version=1, params={})   # 和启动同一毫秒
            clock.advance(5)
            await begin(kernel, "op-new", OperationType.PARTIAL_CLOSE, scope="position:13")
            await begin(kernel, "op-new-start", OperationType.START, scope="m1")

        kernel.engine.watch.start = start_then_accept
        await kernel.start(serve_http=False, run_jobs=False)

        assert (await kernel.operations.get("op-same-ms")).started_ms == boot_ms
        for op_id in ("op-same-ms", "op-new", "op-new-start"):
            record = await kernel.operations.get(op_id)
            assert record.status is OperationStatus.RUNNING and record.result is None and record.ended_ms is None
        for op_id in ("op-old", "op-old-start"):
            assert (await kernel.operations.get(op_id)).status is OperationStatus.ABORTED
        assert [alert[3] for alert in alerts if alert[1] == "operation_interrupted"] == [
            "operation_interrupted:op-old"]
    finally:
        await kernel.stop()


async def test_one_operation_that_cannot_be_closed_does_not_stop_the_others(tmp_path, clock):
    kernel = build(tmp_path, clock)
    try:
        await begin(kernel, "op-a", OperationType.CLOSE_ONE)
        await begin(kernel, "op-b", OperationType.START)
        read_ack = kernel.engine.commands.read_ack

        async def failing(cid: str):
            if cid == "op-a":
                raise RuntimeError("回执读出错")
            return await read_ack(cid)

        kernel.engine.commands.read_ack = failing
        await kernel.start(serve_http=False, run_jobs=False)                  # 启动不因此失败
        assert (await kernel.operations.get("op-a")).status is OperationStatus.RUNNING   # 留着，下次启动再收
        assert (await kernel.operations.get("op-b")).status is OperationStatus.ABORTED
    finally:
        await kernel.stop()


async def test_finished_operations_are_left_alone(tmp_path, clock):
    kernel = build(tmp_path, clock)
    try:
        await begin(kernel, "op-done", OperationType.CLOSE_ONE)
        await kernel.operations.finish("op-done", OperationStatus.UNKNOWN, result={"message": "等过了时限"})
        write_ack(tmp_path, "op-done", "ok", kind="close_one")                 # 晚到的回执
        await kernel.start(serve_http=False, run_jobs=False)
        record = await kernel.operations.get("op-done")
        assert record.status is OperationStatus.UNKNOWN and record.result == {"message": "等过了时限"}
    finally:
        await kernel.stop()


# ---------------------------------------------------------------- P4 K3（§4.1、§4.5、§4.11、§4.15、§4.17）


async def test_p4_shutdown_stops_the_watch_before_the_writer(tmp_path, clock):
    """§4.1：关停时监视先停、写入器后停（都在保护层那一个钩子里）。"""
    kernel = build(tmp_path, clock)
    order: list[str] = []
    await kernel.start(serve_http=False, run_jobs=False)
    mark(kernel.engine.watch, "stop", order, "watch.stop")
    mark(kernel.engine.writer, "stop", order, "writer.stop")
    await kernel.stop()
    assert order == ["watch.stop", "writer.stop"]
    assert kernel.engine.watch._stopped is True
    await kernel.engine.watch.tick()                                          # 停了以后的检查直接返回
    assert read_json(tmp_path / "bridge" / "control" / "settings.json")["written_ms"] == NOW


async def test_p4_monitored_symbols_fall_back_to_the_engine_positions_when_the_list_judgement_fails(
        tmp_path, clock, caplog):
    """§4.5：名单判定抛异常时记一条日志、只用引擎持仓的币；K 线照样落盘。"""
    engine_ledger = make_engine(tmp_path / "bridge", heartbeat_ms=NOW)
    try:
        engine_ledger.add_position("TIA/USDT", "short")
        stub = ListStub(list_view("ZKUSDT", "EULUSDT"))
        async with started(tmp_path, clock, listsync=stub) as kernel:
            await kernel.jobs["list_poll"]()
            assert await kernel.monitored_symbols() == ["EULUSDT", "TIAUSDT", "ZKUSDT"]

            async def broken_watchlist():
                raise RuntimeError("名单判定坏了")

            kernel.engine.watchlist = broken_watchlist
            with caplog.at_level("ERROR", logger="dmr_kernel.core.scheduler"):
                assert await kernel.monitored_symbols() == ["TIAUSDT"]
            assert [item.getMessage() for item in caplog.records if item.levelname == "ERROR"] == [
                "K 线监控集合：取名单成员出错，这一次只用引擎持仓的币"]
            seen: list[tuple] = []

            async def on_bar_close(timeframe, bar_open_ms, symbols):
                seen.append((timeframe, symbols))

            kernel.candles.on_bar_close = on_bar_close
            await kernel.jobs["bar_close_short"]()
            assert seen == [("30m", ["TIAUSDT"])]
    finally:
        engine_ledger.close()


async def test_p4_monitored_symbols_are_empty_when_both_sources_fail_and_list_only_when_positions_fail(
        tmp_path, clock, caplog):
    stub = ListStub(list_view("ZKUSDT", "EULUSDT"))
    async with started(tmp_path, clock, listsync=stub) as kernel:
        await kernel.jobs["list_poll"]()

        async def broken_positions():
            raise RuntimeError("持仓读不出")

        kernel.engine.positions = broken_positions
        with caplog.at_level("ERROR", logger="dmr_kernel.core.scheduler"):
            assert await kernel.monitored_symbols() == ["EULUSDT", "ZKUSDT"]   # 只用名单成员

            async def broken_watchlist():
                raise RuntimeError("名单判定坏了")

            kernel.engine.watchlist = broken_watchlist
            assert await kernel.monitored_symbols() == []
        assert [item.getMessage() for item in caplog.records if item.levelname == "ERROR"] == [
            "K 线监控集合：取引擎持仓出错，这一次只用名单成员",
            "K 线监控集合：取名单成员出错，这一次只用引擎持仓的币",
            "K 线监控集合：取引擎持仓出错，这一次只用名单成员"]


async def test_p4_a_pending_command_whose_expiry_is_out_of_the_date_range_is_still_closed_as_unknown(tmp_path, clock):
    """§4.11：外来指令文件的 expires_ms 超出日期范围：收尾照常记结果未知，时间写「时间未知」，启动不出错。"""
    kernel = build(tmp_path, clock)
    try:
        await begin(kernel, "op-far", OperationType.CLOSE_ONE, scope="position:11")
        write_command(tmp_path, "op-far", kind="close_one", expires_ms=10**17, seq=1)
        await kernel.start(serve_http=False, run_jobs=False)
        record = await kernel.operations.get("op-far")
        assert record.status is OperationStatus.UNKNOWN
        assert record.result == {
            "interrupted": True,
            "reason": "指令还在等引擎处理，最晚 时间未知 过期；引擎可能照常执行，请先看持仓再决定是否重发",
            "op_type": "close_one", "command_op_id": "op-far", "expires_ms": 10**17}
    finally:
        await kernel.stop()


async def test_p4_a_successful_rules_refresh_is_logged_at_start_and_in_the_hourly_job(tmp_path, clock, caplog):
    """§4.15：刷新成功记一条 INFO（启动时和整点作业两处）。"""
    kernel = build(tmp_path, clock)
    try:
        with caplog.at_level("INFO", logger="dmr_kernel.core.scheduler"):
            await kernel.start(serve_http=False, run_jobs=False)
            assert [item.getMessage() for item in caplog.records
                    if item.getMessage().startswith("合约清单已刷新")] == ["合约清单已刷新：3 个合约（Binance 公共行情）"]
            caplog.clear()
            await kernel.jobs["rules_refresh"]()
        refreshed = [item for item in caplog.records if item.getMessage().startswith("合约清单")]
        assert [(item.levelname, item.getMessage()) for item in refreshed] == [
            ("INFO", "合约清单已刷新：3 个合约（Binance 公共行情）")]
    finally:
        await kernel.stop()


async def test_p4_a_failed_rules_refresh_with_an_old_list_logs_only_the_warning(tmp_path, clock, caplog):
    """§4.15：刷新失败而旧清单还在：只有基类那条警告，没有「已刷新」。启动时就失败：只有启动那条警告。"""
    from dmr_kernel.core.types import Unknown

    adapter = fake_adapter()
    kernel = build(tmp_path, clock, adapter=adapter)
    try:
        await kernel.start(serve_http=False, run_jobs=False)
        assert len(kernel.rules.all()) == 3
        adapter.set_read("load_instruments", Unknown("交易所读不到"))
        with caplog.at_level("INFO", logger="dmr_kernel.core.scheduler"):
            await kernel.jobs["rules_refresh"]()
        assert [(item.levelname, item.getMessage()) for item in caplog.records
                if item.getMessage().startswith("合约清单")] == [("WARNING", "合约清单刷新失败，继续使用旧清单")]
        assert len(kernel.rules.all()) == 3
    finally:
        await kernel.stop()

    caplog.clear()
    failing = fake_adapter()
    failing.set_read("load_instruments", Unknown("交易所读不到"))
    second = build(tmp_path / "second", clock, adapter=failing)
    try:
        with caplog.at_level("INFO", logger="dmr_kernel.core.scheduler"):
            await second.start(serve_http=False, run_jobs=False)
        messages = [item.getMessage() for item in caplog.records]
        assert "启动时没有读到合约清单（交易所读不到或清单为空）" in messages
        assert not [text for text in messages if text.startswith("合约清单已刷新")]
    finally:
        await second.stop()


async def test_p4_an_interrupted_close_closed_out_by_its_ack_carries_the_same_close_keys(tmp_path, clock):
    """§4.17：「平掉此仓」「部分平仓」按回执收尾时，结果里有和正常路径相同的七个键。"""
    kernel = build(tmp_path, clock)
    try:
        await begin(kernel, "op-close", OperationType.CLOSE_ONE, scope="position:11")
        await begin(kernel, "op-partial", OperationType.PARTIAL_CLOSE, scope="position:12")
        await begin(kernel, "op-unknown", OperationType.PARTIAL_CLOSE, scope="position:13")
        write_ack(tmp_path, "op-close", "ok", kind="close_one", per_position=[
            {"symbol": "EULUSDT", "side": "long", "result": "closed", "order_id": "9", "reason": None,
             "remaining_amount": 0.0}])
        write_ack(tmp_path, "op-partial", "ok", kind="partial_close", per_position=[
            {"symbol": "ZKUSDT", "side": "short", "result": "partially_closed", "order_id": "10", "reason": None,
             "remaining_amount": 3.0}])
        write_ack(tmp_path, "op-unknown", "failed", kind="partial_close", reason="internal_error")
        await kernel.start(serve_http=False, run_jobs=False)

        seven = ("outcome", "position_closed", "intent_id", "state", "filled_qty", "order_id", "remaining_amount")
        closed = await kernel.operations.get("op-close")
        assert closed.status is OperationStatus.SUCCEEDED and closed.result["recovered_after_restart"] is True
        assert set(closed.result) == COMMON_KEYS | set(seven) | {"recovered_after_restart"}
        assert tuple(closed.result[key] for key in seven) == ("closed", True, None, "ok", None, "9", 0.0)
        partial = await kernel.operations.get("op-partial")
        assert partial.status is OperationStatus.SUCCEEDED
        assert tuple(partial.result[key] for key in seven) == ("closed", False, None, "ok", None, "10", 3.0)
        unknown = await kernel.operations.get("op-unknown")
        assert unknown.status is OperationStatus.UNKNOWN
        assert tuple(unknown.result[key] for key in seven) == ("unknown", None, None, "failed", None, None, None)
    finally:
        await kernel.stop()


# ---------------------------------------------------------------- P4 §5.2、§13 M1：部署标记（K4）


def kernel_marker(tmp_path: Path) -> Path:
    return tmp_path / "bridge" / "control" / "kernel_current.json"


async def test_p4_build_writes_the_deployment_marker_and_stop_leaves_it(tmp_path, clock):
    kernel = build(tmp_path, clock)
    try:
        data = read_json(kernel_marker(tmp_path))
        assert data == {"schema": 1, "env": "engine", "pid": os.getpid(), "started_ms": NOW,
                        "webui_root": str(tmp_path / "webui"), "var_dir": str(tmp_path / "var"),
                        "kernel_host": "127.0.0.1", "kernel_port": 18200, "bridge_dir": str(tmp_path / "bridge")}
        assert "kernel_boot_id" not in data                                   # §13 M1
    finally:
        await kernel.stop()
    assert read_json(kernel_marker(tmp_path))["pid"] == os.getpid()          # 内核退出时不删：内核死了以后正是要靠它


async def test_p4_no_marker_is_written_while_a_stub_kernel_is_writing(tmp_path, clock):
    bridge = make_bridge_dirs(tmp_path / "bridge")
    write_json(bridge / "control" / "settings.json", {"written_ms": NOW - 1_000, "settings_version": 3,
                                                      "gate": "stopped", "kernel_boot_id": "stub-1234"})
    with pytest.raises(KernelError, match="替身内核（control_stub）正在往这个桥接目录写设置"):
        build(tmp_path, clock)
    assert not kernel_marker(tmp_path).exists()                               # 替身写入检查通过之后才写


async def test_p4_a_marker_that_cannot_be_written_stops_the_build_and_releases_the_lock(tmp_path, clock):
    make_bridge_dirs(tmp_path / "bridge")
    kernel_marker(tmp_path).mkdir()                                           # 同名目录占着：改名一定失败
    with pytest.raises(KernelError, match=r"^部署标记写不进去：.*kernel_current\.json（IsADirectoryError："):
        build(tmp_path, clock)
    assert not (tmp_path / "var" / "kernel" / "ledger.sqlite").exists()       # 账本没有打开：内核不启动
    acquire_writer_lock(bridge_layout(tmp_path / "bridge")).release()        # 写入锁已经放开
    assert kernel_marker(tmp_path).is_dir()


# ---------------------------------------------------------------- X1 §3.11：装配应急平仓通道（X1k 追加）


async def test_without_the_rescue_switch_the_engine_has_no_rescue_channel(tmp_path, clock):
    kernel = build(tmp_path, clock)
    try:
        assert kernel.engine.rescue is None
        assert kernel.app.state.engine.rescue is None
    finally:
        await kernel.stop()


@pytest.mark.parametrize("unit", ["manual", "dmr-engine-rescue.service"])
async def test_with_the_rescue_switch_the_engine_gets_a_channel_holding_the_module_start_command(tmp_path, clock,
                                                                                                unit):
    from dmr_kernel.bridge import rescue

    bridge = tmp_path / "data" / "bit_multi"                        # 单元名档只认缺省的桥接目录
    settings = engine_settings(tmp_path, DMR_BRIDGE_DIR=str(bridge), DMR_ENGINE_RESCUE_UNIT=unit)
    kernel = build(tmp_path, clock, settings=settings)
    try:
        channel = kernel.engine.rescue
        assert isinstance(channel, rescue.RescueChannel)
        assert channel.unit == unit and channel.root == bridge and channel.clock is clock
        assert channel._run is rescue.real_systemctl_run              # 此刻是公共夹具换上的那个（不调用它）
        assert channel._snapshot == kernel.engine.snapshot
        assert channel._ledger is kernel.ledger and channel._notifier is kernel.notifier
        assert channel.stage is None
    finally:
        await kernel.stop()

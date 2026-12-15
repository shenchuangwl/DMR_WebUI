"""bridge.watch：引擎监视。链路变化的告警和事件、引擎重启后关闸（TV-27）、兜底关闸、账本有新内容时发事件帧、
晚到的回执，以及「任何一步、任何一行出错都不拖累别的」。

用真的账本、模型状态、写入器、指令通道和读取器；引擎一侧是 ``bridge_kit`` 建在 ``tmp_path`` 里的假账本和指向文件。
时钟是 ``ManualClock``。测试不导入引擎的任何模块，也不把 ``position_id`` 当成一笔仓存续期内的不变量。
"""
from __future__ import annotations

import asyncio
import inspect
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from bridge_kit import (
    HALF_HOUR_MS,
    T0,
    make_engine,
    order_row_close,
    order_row_dry_error,
    order_row_open,
    order_row_stop_cancel,
    order_row_stop_place,
    read_json,
    write_json,
    write_pointer,
)
from dmr_kernel.bridge import EngineBridge, bridge_layout, position_id
from dmr_kernel.bridge import watch as watch_module
from dmr_kernel.bridge.watch import MAX_ORDER_FRAMES, EngineWatch
from dmr_kernel.bridge.writer import BridgeWriter, CommandChannel, WatchlistSource
from dmr_kernel.core.clock import ManualClock
from dmr_kernel.core.events import (
    Event,
    EventBus,
    ModelStateChanged,
    OrderStateChanged,
    PositionChanged,
    PositionClosed,
    ReconcileCompleted,
    StreamStatusChanged,
)
from dmr_kernel.core.modelstate import ModelStateService
from dmr_kernel.core.types import AlertLevel, Gate, OpLock, PositionSide
from dmr_kernel.ledger import repo_audit
from dmr_kernel.ledger.engine_reader import EngineReader
from tests.support.ledger import temp_ledger
from tests.unit.listsync.listsync_world import FakeNotifier

NOW = T0 + 5000
KERNEL_BOOT = "k" + "ab" * 16
FRAME_EVENTS = (OrderStateChanged, PositionChanged, PositionClosed, ReconcileCompleted)


class RulesBox:
    def all(self) -> list:
        return []


class World:
    def __init__(self, tmp_path: Path, ledger) -> None:
        self.clock = ManualClock(NOW)
        self.ledger = ledger
        self.bus = EventBus()
        self.events: list[Event] = []
        publish = self.bus.publish
        self.bus.publish = lambda event: (self.events.append(event), publish(event))[1]   # 记下发布过的每个事件
        self.notifier = FakeNotifier()
        self.bridge_dir = tmp_path / "bridge"
        self.engine = make_engine(self.bridge_dir, heartbeat_ms=NOW)
        self.layout = bridge_layout(self.bridge_dir)
        self.config = {"trade_notional_usdt": Decimal("10"), "timeframe_short": "30m", "timeframe_long": "2h",
                       "max_symbols": 30,
                       "engine_capital_usdt": None, "engine_leverage_cap": Decimal("10"),
                       "trade_notional_max_usdt": Decimal("100"), "engine_live_confirm": False,
                       "engine_long_program": False,
                       # 第二阶段（§4.4「夹具补键」）：四个新配置项的缺省值
                       "trade_notional_by_symbol": {}, "engine_expected_leverage_max": None,
                       "engine_expected_margin_mode": None, "engine_expected_multi_assets": None}
        self.modelstate = ModelStateService(ledger, self.bus, self.clock)
        self.lists = WatchlistSource(list_view=lambda: None, rules=RulesBox(), clock=self.clock)
        self.writer = BridgeWriter(layout=self.layout, clock=self.clock, bus=self.bus, ledger=ledger,
                                   notifier=self.notifier, modelstate=self.modelstate,
                                   config_get=self.config.__getitem__, watchlist=self.lists,
                                   kernel_boot_id=KERNEL_BOOT)
        self.commands = CommandChannel(layout=self.layout, clock=self.clock)
        self.reader = EngineReader(self.bridge_dir, now_ms=self.clock.now_ms)
        self.facade = EngineBridge(layout=self.layout, clock=self.clock, reader=self.reader, writer=self.writer,
                                   commands=self.commands, config_get=self.config.__getitem__, lists=self.lists,
                                   kernel_boot_id=KERNEL_BOOT)
        self.watch = EngineWatch(engine=self.facade, clock=self.clock, bus=self.bus, notifier=self.notifier,
                                 modelstate=self.modelstate)
        self.facade.watch = self.watch                       # 装配层的两句（§8.2）
        self.writer.boot_guard = self.watch.boot_changed

    async def begin(self, *, gate: Gate = Gate.STOPPED) -> None:
        """照内核的启动顺序：模型状态 → 写入器写第一遍 → 监视做第一次检查。然后清掉记下的事件和告警。"""
        await self.modelstate.load()
        if gate is Gate.RUNNING:
            await self.modelstate.set_gate(Gate.RUNNING, reason="测试：开闸")
        await self.writer.write_now()
        await self.watch.start()
        self.forget()

    def forget(self) -> None:
        self.events.clear()
        self.notifier.alerts.clear()

    def beat(self, advance_ms: int = 10_000) -> None:
        """过 ``advance_ms`` 毫秒，引擎写一次心跳。"""
        self.clock.advance(advance_ms)
        self.engine.heartbeat(self.clock.now_ms())

    def restart_engine(self, boot_id: str, **state: Any) -> None:
        """引擎重启：账本里的启动编号、指向文件都换成新的，心跳是现在。新进程还没有解锁。"""
        state.setdefault("gate_armed", "0")
        self.engine.start(boot_id=boot_id, started_ms=self.clock.now_ms(), heartbeat_ms=self.clock.now_ms(), **state)
        write_pointer(self.bridge_dir, boot_id=boot_id, started_ms=self.clock.now_ms())

    def of(self, *types: type) -> list[Event]:
        return [event for event in self.events if isinstance(event, types)]

    def frames(self) -> list[Event]:
        return self.of(*FRAME_EVENTS)

    def alerts(self, kind: str) -> list[dict]:
        return [alert for alert in self.notifier.alerts if alert["kind"] == kind]

    def kinds(self) -> list[str]:
        return self.notifier.kinds()

    def gate(self) -> Gate:
        return self.modelstate.current().gate

    def settings(self) -> dict:
        return read_json(self.layout.settings)

    async def gate_audits(self) -> list[str]:
        rows = await self.ledger.read(repo_audit.recent, action="model_state.gate")
        return [str(row.after) + str(getattr(row, "reason", "")) + str(row.result) for row in reversed(rows)]


@pytest.fixture
def world(tmp_path):
    clock = ManualClock(NOW)
    with temp_ledger(tmp_path, clock) as ledger:
        built = World(tmp_path, ledger)
        yield built
        built.engine.close()


async def settle(world: World) -> None:
    """让 ``boot_changed`` 安排的那一次检查跑完。不按真实耗时设紧的上限（这台主机吃紧时线程里的读写可能很慢），
    等不到由协程测试自己的超时兜底。"""
    pending = world.watch._scheduled
    if pending is not None:
        await asyncio.wait_for(asyncio.shield(pending), timeout=50)


# ====================================================================== 第一次检查


async def test_first_check_records_the_baseline_and_link_but_sends_no_position_or_order_events(world):
    world.engine.add_position("EUL/USDT", "long")
    world.engine.add_order(order_row_open("EUL/USDT"))
    cycle_id = world.engine.add_cycle(trigger_ms=T0)
    world.engine.add_account_snapshot(cycle_id=cycle_id)
    assert (world.watch.known_boot_id, world.watch.link, world.watch.reason) == (None, "missing", None)
    await world.modelstate.load()
    await world.watch.start()
    assert (world.watch.known_boot_id, world.watch.link, world.watch.reason) == ("boot-a", "ok", None)
    assert world.frames() == [] and world.of(StreamStatusChanged) == []           # 只记基线和链路状态
    assert world.kinds() == [] and world.gate() is Gate.STOPPED
    await world.watch.tick()                                                         # 没有新内容：还是什么都不发
    assert world.frames() == [] and world.kinds() == []


async def test_first_check_when_the_ledger_is_missing_takes_its_baseline_from_the_next_readable_check(world):
    world.engine.add_position("EUL/USDT", "long")
    pointer = read_json(world.layout.pointer)
    world.layout.pointer.unlink()
    await world.modelstate.load()
    await world.watch.start()
    assert (world.watch.known_boot_id, world.watch.link, world.watch.reason) == (None, "missing", "pointer_missing")
    assert world.events == [] or world.frames() == []
    write_json(world.layout.pointer, pointer)
    await world.watch.tick()
    assert (world.watch.known_boot_id, world.watch.link) == ("boot-a", "ok")
    assert world.frames() == []                                                      # 账本第一次读到：只记基线
    assert world.kinds() == ["engine_connected"]
    world.engine.add_position("ZK/USDT", "short")
    await world.watch.tick()
    assert [event.symbol for event in world.of(PositionChanged)] == ["ZKUSDT"]


# ====================================================================== 链路


async def test_link_changes_raise_one_alert_and_one_event_each(world):
    await world.begin(gate=Gate.RUNNING)
    world.clock.advance(60_000)
    await world.watch.tick()
    assert world.watch.link == "ok" and world.kinds() == [] and world.of(StreamStatusChanged) == []

    world.clock.advance(5_000)                                                       # 心跳 65 秒没有更新
    await world.watch.tick()
    assert (world.watch.link, world.watch.reason) == ("lost", "引擎心跳已 65 秒没有更新")
    lost = world.alerts("engine_lost")
    assert len(lost) == 1 and lost[0]["level"] is AlertLevel.CRITICAL
    assert lost[0]["dedupe_key"] == "engine_lost:boot-a"
    assert "引擎心跳已 65 秒没有更新" in lost[0]["message"] and "止损单" in lost[0]["message"]
    assert "2026-12-02 20:00:05 UTC" in lost[0]["message"]                           # 最后一次心跳的时间
    assert world.of(StreamStatusChanged) == [StreamStatusChanged(state="interrupted", reason="引擎心跳已 65 秒没有更新",
                                                                 at_ms=world.clock.now_ms())]
    assert world.gate() is Gate.RUNNING                                              # 失联时内核不改开仓闸

    world.forget()
    world.clock.advance(10_000)
    await world.watch.tick()                                                         # 还是 lost：不重复
    assert world.watch.link == "lost" and world.kinds() == [] and world.of(StreamStatusChanged) == []

    world.beat()
    await world.watch.tick()
    assert (world.watch.link, world.watch.reason) == ("ok", None)
    connected = world.alerts("engine_connected")
    assert len(connected) == 1 and connected[0]["level"] is AlertLevel.INFO
    assert all(text in connected[0]["message"] for text in ("dry", "short", "boot-a"))
    assert world.of(StreamStatusChanged) == [StreamStatusChanged(state="connected", reason="",
                                                                 at_ms=world.clock.now_ms())]

    world.forget()
    world.layout.pointer.unlink()
    await world.watch.tick()
    assert (world.watch.link, world.watch.reason) == ("missing", "pointer_missing")
    gone = world.alerts("engine_ledger_unavailable")
    assert len(gone) == 1 and gone[0]["level"] is AlertLevel.WARNING
    assert gone[0]["dedupe_key"] == "engine_ledger_unavailable:pointer_missing"
    assert "pointer_missing" in gone[0]["message"]
    assert world.of(StreamStatusChanged) == [StreamStatusChanged(state="stopped", reason="pointer_missing",
                                                                 at_ms=world.clock.now_ms())]
    assert world.gate() is Gate.RUNNING and world.watch.known_boot_id == "boot-a"    # 指向文件读不到：不动闸，基线保留


# ====================================================================== 引擎重启后关闸


async def test_engine_restart_closes_a_running_gate_and_rewrites_the_file_at_once(world):
    """TV-27 的内核一侧：启动编号变了 → 闸从运行中变成已停止，settings.json 立即是 stopped。"""
    await world.begin(gate=Gate.RUNNING)
    assert world.settings()["gate"] == "running"
    version_before = world.modelstate.current().version
    world.clock.advance(3000)
    world.restart_engine("boot-b-0123456789")
    await world.watch.tick()
    assert world.gate() is Gate.STOPPED and world.modelstate.current().version == version_before + 1
    assert world.watch.known_boot_id == "boot-b-0123456789"
    settings = world.settings()
    assert (settings["gate"], settings["written_ms"]) == ("stopped", world.clock.now_ms())   # 没有等 10 秒的定时写入
    assert world.writer.status["settings_ok"] is True                                # 基线先改、后重写：这一次不算「引擎重启了」
    restarted = world.alerts("engine_restarted")
    assert len(restarted) == 1 and restarted[0]["level"] is AlertLevel.WARNING
    assert restarted[0]["message"] == "引擎重启了，开仓闸已置回已停止，需要重新按启动"
    assert len(world.of(ModelStateChanged)) == 1
    audits = await world.ledger.read(repo_audit.recent, action="model_state.gate")
    assert "引擎重启（启动编号 boot-a → boot-b-0），开仓闸置回已停止" in str(audits[0])

    world.forget()
    world.beat()
    await world.watch.tick()                                                         # 同一个编号：不再处理
    assert world.alerts("engine_restarted") == [] and world.of(ModelStateChanged) == []


async def test_engine_restart_with_the_gate_already_stopped_does_not_touch_the_gate(world):
    await world.begin()
    version_before = world.modelstate.current().version
    world.clock.advance(3000)
    world.restart_engine("boot-b")
    await world.watch.tick()
    assert world.gate() is Gate.STOPPED and world.modelstate.current().version == version_before   # 不重复改
    assert world.of(ModelStateChanged) == []
    assert world.watch.known_boot_id == "boot-b"
    assert world.settings()["written_ms"] == world.clock.now_ms()                    # 文件照样重写一遍
    started = world.alerts("engine_restarted")
    assert len(started) == 1 and started[0]["level"] is AlertLevel.INFO and started[0]["message"] == "引擎已启动"


async def test_note_boot_makes_that_boot_id_the_baseline_and_a_later_restart_still_closes_the_gate(world):
    await world.begin()
    world.clock.advance(3000)
    world.restart_engine("boot-b", gate_armed="1")
    world.watch.note_boot("boot-b")                          # 「启动」自检全过之后、开闸之前
    await world.modelstate.set_gate(Gate.RUNNING, reason="测试：启动")
    world.forget()
    await world.watch.tick()
    assert world.gate() is Gate.RUNNING and world.alerts("engine_restarted") == []   # 同一个编号不再触发关闸
    world.beat()
    await world.watch.tick()
    assert world.gate() is Gate.RUNNING

    world.clock.advance(3000)
    world.restart_engine("boot-c")
    await world.watch.tick()
    assert world.gate() is Gate.STOPPED and world.watch.known_boot_id == "boot-c"    # 换一个编号照常关闸
    assert len(world.alerts("engine_restarted")) == 1


def test_note_boot_is_synchronous_and_only_moves_the_baseline(world):
    assert not inspect.iscoroutinefunction(EngineWatch.note_boot)
    world.layout.pointer.unlink()                            # 没有指向文件、模型状态也没加载：它都不去碰
    assert world.watch.note_boot("boot-z") is None
    assert world.watch.known_boot_id == "boot-z"
    assert (world.watch.link, world.watch.reason) == ("missing", None)
    assert world.events == [] and world.notifier.alerts == []
    assert not world.layout.settings.exists()


async def test_boot_changed_has_four_outcomes(world):
    await world.modelstate.load()
    assert await world.watch.boot_changed() is False                                 # 基线是 None
    assert world.watch._scheduled is None
    await world.watch.start()
    assert await world.watch.boot_changed() is False                                 # 和基线相同
    pointer = read_json(world.layout.pointer)
    world.layout.pointer.unlink()
    assert await world.watch.boot_changed() is False                                 # 指向文件读不到
    world.layout.pointer.write_text("{not json", encoding="utf-8")
    assert await world.watch.boot_changed() is False
    write_json(world.layout.pointer, pointer)
    assert world.watch._scheduled is None and world.watch.known_boot_id == "boot-a"

    await world.modelstate.set_gate(Gate.RUNNING, reason="测试：开闸")
    world.restart_engine("boot-b")
    assert await world.watch.boot_changed() is True                                  # 和基线不同
    first = world.watch._scheduled
    assert first is not None
    assert world.watch.known_boot_id == "boot-a" and world.gate() is Gate.RUNNING    # 它自己不改基线、不动闸
    assert await world.watch.boot_changed() is True
    assert world.watch._scheduled is first                                           # 已经有一次在排队：不重复安排
    await settle(world)
    assert world.watch.known_boot_id == "boot-b" and world.gate() is Gate.STOPPED    # 这两件事由安排的那次检查做
    assert await world.watch.boot_changed() is False


async def test_boot_changed_lets_an_unexpected_error_out_and_the_writer_then_writes_stopped(world, monkeypatch):
    """裁定 R23：启动编号查不了就不放行新开仓。``boot_changed`` 只把「指向文件读不到」当成没变；别的错误不吞掉，
    写入器（``boot_guard`` 的调用方）据此把这一次的闸写成已停止。"""
    await world.begin(gate=Gate.RUNNING)
    assert world.settings()["gate"] == "running"

    def broken(bridge_dir: Path) -> Any:
        raise RuntimeError("指向文件所在的盘坏了")

    monkeypatch.setattr(watch_module, "read_pointer", broken)
    with pytest.raises(RuntimeError):
        await world.watch.boot_changed()
    assert world.watch._scheduled is None and world.watch.known_boot_id == "boot-a"  # 没有安排检查，基线不动
    world.clock.advance(1000)
    assert await world.writer.write_now() is True                                    # 文件照写
    assert world.settings()["gate"] == "stopped" and world.gate() is Gate.RUNNING    # 只是这一次写给引擎的值
    assert world.writer.status["settings_ok"] is False
    assert "检查引擎启动编号时出错" in world.writer.status["settings_problem"]
    failed = world.alerts("bridge_boot_guard_failed")
    assert len(failed) == 1 and failed[0]["level"] is AlertLevel.WARNING

    monkeypatch.undo()                                                               # 下一次检查不出错就恢复
    world.clock.advance(1000)
    assert await world.writer.write_now() is True
    assert world.settings()["gate"] == "running" and world.writer.status["settings_ok"] is True


async def test_writer_forces_stopped_until_the_watch_has_handled_the_restart(world):
    """§3.4 的 boot_guard 和监视接在一起：引擎刚重启、监视还没检查时，写入器这一次写出 stopped，并立刻触发检查。"""
    await world.begin(gate=Gate.RUNNING)
    world.clock.advance(2000)
    world.restart_engine("boot-b")
    assert await world.writer.write_now() is True
    assert world.settings()["gate"] == "stopped"
    await settle(world)
    assert world.gate() is Gate.STOPPED and world.watch.known_boot_id == "boot-b"
    assert world.writer.status["settings_ok"] is True and world.settings()["gate"] == "stopped"
    assert len(world.alerts("engine_restarted")) == 1


# ====================================================================== 其它告警


async def test_running_gate_with_an_unarmed_engine_is_closed(world):
    await world.begin(gate=Gate.RUNNING)
    world.engine.set_state("gate_armed", "0")
    world.beat()
    await world.watch.tick()
    assert world.gate() is Gate.STOPPED
    alerts = world.alerts("engine_not_armed")
    assert len(alerts) == 1 and alerts[0]["level"] is AlertLevel.WARNING
    assert alerts[0]["message"] == "开仓闸是运行中，但引擎还没有解锁，不会开仓。开仓闸已置回已停止，等引擎解锁后重新按启动"
    audits = await world.ledger.read(repo_audit.recent, action="model_state.gate")
    assert "引擎没有解锁（gate_armed 不是 1），开仓闸置回已停止" in str(audits[0])
    world.forget()
    world.beat()
    await world.watch.tick()                                                         # 闸已经是已停止：不再发
    assert world.alerts("engine_not_armed") == [] and world.of(ModelStateChanged) == []


async def test_unarmed_engine_is_ignored_while_the_gate_is_stopped_or_the_link_is_not_ok(world):
    await world.begin()
    world.engine.set_state("gate_armed", "0")
    world.beat()
    await world.watch.tick()
    assert world.alerts("engine_not_armed") == []                                    # 闸是已停止
    await world.modelstate.set_gate(Gate.RUNNING, reason="测试：开闸")
    world.clock.advance(70_000)                                                      # 链路是 lost：不查
    await world.watch.tick()
    assert world.watch.link == "lost" and world.gate() is Gate.RUNNING
    assert world.alerts("engine_not_armed") == []


async def test_model_mismatch_alert_only_with_an_ok_link_and_no_switch_in_progress(world):
    await world.begin()
    world.engine.set_state("model", "m2")
    world.beat()
    await world.watch.tick()
    alerts = world.alerts("engine_model_mismatch")
    assert len(alerts) == 1 and alerts[0]["level"] is AlertLevel.WARNING
    assert alerts[0]["dedupe_key"] == "engine_model_mismatch:m1:m2"
    assert alerts[0]["message"] == "引擎的模型是 m2，内核的生效模型是 m1：引擎不会新开仓。在网页上切换到 m2 即可对齐"

    world.forget()
    await world.modelstate.acquire_op_lock(OpLock.SWITCHING, owner="op-1")
    world.beat()
    await world.watch.tick()
    assert world.alerts("engine_model_mismatch") == []                               # 切换正在进行：不查
    await world.modelstate.release_op_lock(OpLock.SWITCHING, owner="op-1")

    world.clock.advance(70_000)
    await world.watch.tick()
    assert world.watch.link == "lost" and world.alerts("engine_model_mismatch") == []   # 链路不是 ok：不查

    world.forget()
    world.engine.set_state("model", "m1")
    world.beat()
    await world.watch.tick()
    assert world.alerts("engine_model_mismatch") == []


async def test_failed_selfcheck_is_reported_while_the_gate_is_running(world):
    import json

    await world.begin()
    failing = json.dumps({"hedge_mode": {"ok": False, "detail": "单向持仓"}, "bridge_dir": {"ok": True, "detail": ""},
                          "api_keys": {"ok": False, "detail": "missing"}})
    world.engine.set_state("selfcheck", failing)
    world.beat()
    await world.watch.tick()
    assert world.alerts("engine_selfcheck_failed") == []                             # 闸是已停止：不报
    await world.modelstate.set_gate(Gate.RUNNING, reason="测试：开闸")
    world.beat()
    await world.watch.tick()
    alerts = world.alerts("engine_selfcheck_failed")
    assert len(alerts) == 1 and alerts[0]["level"] is AlertLevel.WARNING
    assert "hedge_mode" in alerts[0]["message"] and "api_keys" in alerts[0]["message"]
    assert "bridge_dir" not in alerts[0]["message"]
    assert alerts[0]["dedupe_key"] == "engine_selfcheck_failed:api_keys,hedge_mode"  # 去重键带项名集合
    assert world.gate() is Gate.RUNNING


# ====================================================================== 晚到的回执


async def test_late_ack_is_reported_once(world):
    await world.begin()
    world.watch.note_timeout("op:1", "x-0123")
    world.watch.note_timeout("op-2", "op-2")
    world.beat()
    await world.watch.tick()
    assert world.alerts("engine_late_ack") == []                                     # 还没有回执
    write_json(world.layout.acks / "x-0123.json", {"op_id": "x-0123", "kind": "close_one", "status": "failed",
                                                   "reason": "close_order_rejected", "per_position": [],
                                                   "warnings": [], "finished_ms": NOW, "mode": "dry"})
    world.beat()
    await world.watch.tick()
    alerts = world.alerts("engine_late_ack")
    assert len(alerts) == 1 and alerts[0]["level"] is AlertLevel.INFO
    assert all(text in alerts[0]["message"] for text in ("op:1", "failed", "close_order_rejected"))
    assert alerts[0]["dedupe_key"] == "engine_late_ack:op:1"
    world.forget()
    world.beat()
    await world.watch.tick()
    assert world.alerts("engine_late_ack") == []                                     # 报过的不再报
    write_json(world.layout.acks / "op-2.json", {"op_id": "op-2", "status": "ok", "reason": None})
    world.layout.pointer.unlink()                                                    # 账本读不到也照样看回执
    await world.watch.tick()
    assert len(world.alerts("engine_late_ack")) == 1 and "op-2" in world.alerts("engine_late_ack")[0]["message"]


async def test_timeout_entries_are_kept_for_an_hour_and_at_most_a_hundred(world):
    await world.begin()
    world.watch.note_timeout("old", "old")
    world.clock.advance(3_600_001)
    world.engine.heartbeat(world.clock.now_ms())
    await world.watch.tick()                                                         # 过了 1 小时：条目清掉
    write_json(world.layout.acks / "old.json", {"op_id": "old", "status": "ok", "reason": None})
    await world.watch.tick()
    assert world.alerts("engine_late_ack") == []

    for index in range(105):
        world.watch.note_timeout(f"op-{index}", f"op-{index}")
    for index in (0, 4, 5, 104):
        write_json(world.layout.acks / f"op-{index}.json", {"op_id": f"op-{index}", "status": "ok", "reason": None})
    await world.watch.tick()
    reported = sorted(alert["dedupe_key"] for alert in world.alerts("engine_late_ack"))
    assert reported == ["engine_late_ack:op-104", "engine_late_ack:op-5"]            # 最早登记的 5 条被挤掉了


# ====================================================================== 账本有新内容时发事件帧


async def test_new_cycle_sends_a_reconcile_event_with_the_account_snapshot_time(world):
    await world.begin()
    cycle_id = world.engine.add_cycle(trigger_ms=T0, finished=False)
    world.beat()
    await world.watch.tick()
    assert world.of(ReconcileCompleted) == []                                        # 一轮还在跑：没有完成、没有新快照
    world.engine.execute("UPDATE cycle SET finished_ms = ? WHERE cycle_id = ?", (T0 + 9000, cycle_id))
    world.engine.add_account_snapshot(ts_ms=T0 + 9100, cycle_id=cycle_id, untracked=[
        {"symbol": "TIA/USDT", "side": "long", "contracts": 1.0, "notional": 5.0}])
    world.beat()
    await world.watch.tick()
    assert world.of(ReconcileCompleted) == [ReconcileCompleted(kind="positions", status="mismatch", at_ms=T0 + 9100)]
    world.forget()
    world.beat()
    await world.watch.tick()
    assert world.of(ReconcileCompleted) == []                                        # 没有更新的一轮：不重复


async def test_new_cycle_status_is_ok_when_every_untracked_position_is_already_held(world):
    """§6.1 的去重：接管当轮，账户快照的未记录清单里的仓都已在 position 表里。"""
    await world.begin()
    world.engine.add_position("EUL/USDT", "long", origin="claimed")
    world.engine.add_position("ZK/USDT", "short", origin="claimed")
    cycle_id = world.engine.add_cycle(trigger_ms=T0)
    world.engine.add_account_snapshot(ts_ms=T0 + 9100, cycle_id=cycle_id, untracked=[
        {"symbol": "EUL/USDT:USDT", "side": "long", "contracts": 10.0, "notional": 15.0},
        {"symbol": "ZK/USDT", "side": "short", "contracts": 100.0, "notional": 5.0}])
    world.beat()
    await world.watch.tick()
    assert world.of(ReconcileCompleted) == [ReconcileCompleted(kind="positions", status="ok", at_ms=T0 + 9100)]


async def test_new_cycle_without_an_account_snapshot_uses_now_and_ok(world):
    await world.begin()
    world.engine.add_account_snapshot(ts_ms=T0 + 100, untracked=[
        {"symbol": "TIA/USDT", "side": "long", "contracts": 1.0, "notional": 5.0}])
    world.beat()
    await world.watch.tick()                                                         # 新的账户快照：mismatch
    assert [event.status for event in world.of(ReconcileCompleted)] == ["mismatch"]
    world.forget()
    world.engine.add_cycle(trigger_ms=T0 + HALF_HOUR_MS)                             # 这一轮没写账户快照
    world.beat()
    await world.watch.tick()
    assert world.of(ReconcileCompleted) == [ReconcileCompleted(kind="positions", status="ok",
                                                               at_ms=world.clock.now_ms())]
    world.forget()
    world.engine.add_account_snapshot(ts_ms=None)                                    # 快照的时间是空
    world.beat()
    await world.watch.tick()
    assert world.of(ReconcileCompleted) == [ReconcileCompleted(kind="positions", status="ok",
                                                               at_ms=world.clock.now_ms())]


async def test_new_orders_become_order_frames(world):
    await world.begin()
    first = world.engine.add_order(order_row_open("EUL/USDT", position_side="LONG", ts_ms=T0 + 1,
                                                  client_order_id="o-1"))
    world.engine.add_order(order_row_close("ZK/USDT", position_side="SHORT", ts_ms=T0 + 2, client_order_id="c-1",
                                           result="failed"))
    world.engine.add_order(order_row_dry_error("EUL/USDT", ts_ms=T0 + 3))
    world.engine.add_order(order_row_stop_place("EUL/USDT", ts_ms=None, client_order_id=None))
    world.beat()
    await world.watch.tick()
    now = world.clock.now_ms()
    assert world.of(OrderStateChanged) == [
        OrderStateChanged(client_order_id="o-1", state="FILLED", intent_id=None, symbol="EULUSDT",
                          position_side=PositionSide.LONG, at_ms=T0 + 1),
        OrderStateChanged(client_order_id="c-1", state="REJECTED", intent_id=None, symbol="ZKUSDT",
                          position_side=PositionSide.SHORT, at_ms=T0 + 2),
        OrderStateChanged(client_order_id="dmr-open-err", state="REJECTED", intent_id=None, symbol="EULUSDT",
                          position_side=PositionSide.LONG, at_ms=T0 + 3),
        OrderStateChanged(client_order_id=f"engine-order-{first + 3}", state="FILLED", intent_id=None,
                          symbol="EULUSDT", position_side=PositionSide.LONG, at_ms=now),
    ]
    assert world.of(ReconcileCompleted) == []                                        # 每一行都发了帧：不用补
    world.forget()
    world.beat()
    await world.watch.tick()
    assert world.of(OrderStateChanged) == []


async def test_batch_with_stop_cancel_and_symbolless_rows_keeps_going_and_is_not_repeated(world):
    await world.begin()
    world.engine.add_order(order_row_open("EUL/USDT", ts_ms=T0 + 1, client_order_id="o-1"))
    world.engine.add_order(order_row_stop_cancel("EUL/USDT", ts_ms=T0 + 2))
    world.engine.add_order(order_row_stop_cancel(None, ts_ms=T0 + 3))
    odd = order_row_open("EUL/USDT", ts_ms=T0 + 4, client_order_id="o-odd")
    odd["position_side"] = "BOTH"
    world.engine.add_order(odd)
    world.engine.add_order(order_row_close("EUL/USDT", ts_ms=T0 + 5, client_order_id="c-1"))
    last = world.engine.add_order(order_row_stop_cancel("ZK/USDT", ts_ms=T0 + 6))
    world.beat()
    await world.watch.tick()                                                         # 不抛异常
    assert [event.client_order_id for event in world.of(OrderStateChanged)] == ["o-1", "c-1"]   # 其余行的帧照发
    assert world.of(ReconcileCompleted) == [ReconcileCompleted(kind="positions", status="ok",
                                                               at_ms=world.clock.now_ms())]   # 补一个刷新
    assert world.watch._marks["order_event_id"] == last                              # 基线前进到这一批的最后一行
    world.forget()
    world.beat()
    await world.watch.tick()
    assert world.frames() == []                                                      # 下一次检查不再重复


async def test_a_row_that_cannot_be_processed_is_skipped_and_the_baseline_still_moves(world, monkeypatch):
    await world.begin()
    world.engine.add_order(order_row_open("EUL/USDT", ts_ms=T0 + 1, client_order_id="o-1"))
    world.engine.add_order(order_row_open("ZK/USDT", ts_ms=T0 + 2, client_order_id="o-bad"))
    last = world.engine.add_order(order_row_open("TIA/USDT", ts_ms=T0 + 3, client_order_id="o-3"))
    real = watch_module.to_raw_symbol

    def picky(symbol: str) -> str:
        if symbol == "ZK/USDT":
            raise RuntimeError("这一行处理不了")
        return real(symbol)

    monkeypatch.setattr(watch_module, "to_raw_symbol", picky)
    world.beat()
    await world.watch.tick()
    assert [event.client_order_id for event in world.of(OrderStateChanged)] == ["o-1", "o-3"]
    assert world.watch._marks["order_event_id"] == last
    world.forget()
    await world.watch.tick()
    assert world.of(OrderStateChanged) == []                                         # 不会卡在那一行上


async def test_order_query_failure_still_moves_the_baseline(world, monkeypatch):
    await world.begin()
    last = world.engine.add_order(order_row_open("EUL/USDT", ts_ms=T0 + 1, client_order_id="o-1"))
    real = world.facade.read

    async def broken(method: str, *args: Any, **kwargs: Any) -> Any:
        if method == "order_events_after":
            raise RuntimeError("读不出来")
        return await real(method, *args, **kwargs)

    monkeypatch.setattr(world.facade, "read", broken)
    world.engine.add_position("EUL/USDT", "long")
    world.beat()
    await world.watch.tick()
    assert world.of(OrderStateChanged) == [] and world.watch._marks["order_event_id"] == last
    assert len(world.of(PositionChanged)) == 1                                       # 后面的比较照做


async def test_only_the_last_fifty_of_many_new_orders_get_a_frame(world):
    assert MAX_ORDER_FRAMES == 50
    await world.begin()
    world.engine.begin()
    for index in range(60):
        world.engine.add_order(order_row_open("EUL/USDT", ts_ms=T0 + index, client_order_id=f"o-{index}"))
    world.engine.commit()
    world.beat()
    await world.watch.tick()
    ids = [event.client_order_id for event in world.of(OrderStateChanged)]
    assert ids == [f"o-{index}" for index in range(10, 60)]
    world.forget()
    await world.watch.tick()
    assert world.of(OrderStateChanged) == []


async def test_position_appearing_changing_and_disappearing(world):
    await world.begin()
    world.engine.add_position("EUL/USDT", "long", entry_ms=T0 - 10, version=1, updated_ms=T0 + 50)
    world.engine.add_position("ZK/USDT", "short", entry_ms=T0 - 20, version=3, updated_ms=None)
    eul, zk = position_id("short", "EUL/USDT", "long", T0 - 10), position_id("short", "ZK/USDT", "short", T0 - 20)
    world.beat()
    await world.watch.tick()
    now = world.clock.now_ms()
    assert sorted(world.of(PositionChanged), key=lambda e: e.symbol) == [
        PositionChanged(position_id=eul, symbol="EULUSDT", side=PositionSide.LONG, cause="engine_open", version=1,
                        at_ms=T0 + 50),
        PositionChanged(position_id=zk, symbol="ZKUSDT", side=PositionSide.SHORT, cause="engine_open", version=3,
                        at_ms=now),
    ]
    assert world.of(PositionClosed) == []

    world.forget()
    world.engine.execute("UPDATE position SET version = 2, updated_ms = ? WHERE symbol = 'EUL/USDT'", (T0 + 70,))
    world.beat()
    await world.watch.tick()
    assert world.of(PositionChanged) == [PositionChanged(position_id=eul, symbol="EULUSDT", side=PositionSide.LONG,
                                                         cause="engine_update", version=2, at_ms=T0 + 70)]
    assert world.of(PositionClosed) == []

    world.forget()
    world.engine.remove_position("ZK/USDT", "short")
    world.beat()
    await world.watch.tick()
    assert world.of(PositionClosed) == [PositionClosed(position_id=zk, symbol="ZKUSDT", side=PositionSide.SHORT,
                                                       exit_reason="unknown", at_ms=world.clock.now_ms())]
    assert world.of(PositionChanged) == []

    world.forget()
    world.beat()
    await world.watch.tick()
    assert world.frames() == []


async def test_a_position_row_that_cannot_be_converted_only_affects_itself(world):
    await world.begin()
    world.engine.add_position("EUL/USDT", "long")
    world.engine.add_position("ZK/USDT", "sideways")
    world.beat()
    await world.watch.tick()
    assert [event.symbol for event in world.of(PositionChanged)] == ["EULUSDT"]


async def test_missing_ledger_is_not_compared_and_does_not_move_the_baselines(world):
    await world.begin()
    world.engine.add_position("EUL/USDT", "long")
    world.beat()
    await world.watch.tick()
    assert len(world.of(PositionChanged)) == 1
    marks = dict(world.watch._marks)
    pointer = read_json(world.layout.pointer)
    world.forget()
    world.layout.pointer.unlink()
    world.engine.add_order(order_row_open("EUL/USDT", client_order_id="while-missing"))
    await world.watch.tick()
    assert world.frames() == [] and world.watch._marks == marks                      # 不比较、不改基线：持仓没有「消失」
    write_json(world.layout.pointer, pointer)
    world.forget()
    await world.watch.tick()
    assert [event.client_order_id for event in world.of(OrderStateChanged)] == ["while-missing"]
    assert world.of(PositionClosed) == [] and world.of(PositionChanged) == []


async def test_switching_to_another_ledger_with_smaller_ids_does_not_silence_the_frames(world):
    """引擎从演练换到真实（另一个账本文件，编号从头数）：监视不会因为新账本的编号比旧基线小而一直不发帧。"""
    world.engine.begin()
    for index in range(5):
        world.engine.add_order(order_row_open("EUL/USDT", ts_ms=T0 + index, client_order_id=f"dry-{index}"))
        world.engine.add_account_snapshot(cycle_id=world.engine.add_cycle(trigger_ms=T0 + index * HALF_HOUR_MS))
    world.engine.commit()
    world.engine.add_position("EUL/USDT", "long", entry_ms=T0 - 10)
    await world.begin()
    assert world.watch._marks == {"finished_cycle_id": 5, "account_snapshot_id": 5, "order_event_id": 5}

    world.clock.advance(3000)
    live = make_engine(world.bridge_dir, mode="live", boot_id="boot-live", started_ms=world.clock.now_ms(),
                       heartbeat_ms=world.clock.now_ms())
    try:
        await world.watch.tick()                             # 第一次读到新账本：编号都变小了
        assert world.of(OrderStateChanged) == [] and world.of(ReconcileCompleted) == []
        assert [event.symbol for event in world.of(PositionClosed)] == ["EULUSDT"]   # 旧账本里的持仓不在新账本里
        assert world.watch._marks == {"finished_cycle_id": None, "account_snapshot_id": None, "order_event_id": None}

        world.forget()
        live.add_order(order_row_open("ZK/USDT", ts_ms=T0 + 50, client_order_id="live-1"))
        live.add_account_snapshot(ts_ms=T0 + 60, cycle_id=live.add_cycle(trigger_ms=T0))
        world.clock.advance(10_000)
        live.heartbeat(world.clock.now_ms())
        await world.watch.tick()                             # 新账本的第 1 条、第 1 轮：照常发帧
        assert [event.client_order_id for event in world.of(OrderStateChanged)] == ["live-1"]
        assert world.of(ReconcileCompleted) == [ReconcileCompleted(kind="positions", status="ok", at_ms=T0 + 60)]
    finally:
        live.close()


# ====================================================================== 容错和串行


async def test_a_failing_step_does_not_stop_the_later_steps(world, monkeypatch):
    await world.begin(gate=Gate.RUNNING)

    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("这一步坏了")

    monkeypatch.setattr(world.watch, "_check_link", boom)
    world.engine.set_state("gate_armed", "0")
    world.engine.add_position("EUL/USDT", "long")
    world.watch.note_timeout("op-1", "op-1")
    write_json(world.layout.acks / "op-1.json", {"op_id": "op-1", "status": "ok", "reason": None})
    world.beat()
    await world.watch.tick()                                                         # 绝不抛异常
    assert world.gate() is Gate.STOPPED and len(world.alerts("engine_not_armed")) == 1   # 7.4 照做
    assert len(world.of(PositionChanged)) == 1                                       # 7.5 照做
    assert len(world.alerts("engine_late_ack")) == 1


async def test_a_failing_boot_check_or_snapshot_does_not_raise(world, monkeypatch):
    await world.begin(gate=Gate.RUNNING)

    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("坏了")

    monkeypatch.setattr(world.watch, "_check_boot", boom)
    world.engine.add_position("EUL/USDT", "long")
    world.beat()
    await world.watch.tick()
    assert len(world.of(PositionChanged)) == 1                                       # 启动编号那一步坏了，后面照做
    monkeypatch.undo()

    monkeypatch.setattr(world.facade, "snapshot", boom)
    world.clock.advance(1000)
    world.restart_engine("boot-b")
    world.forget()
    await world.watch.tick()                                                         # 读快照坏了：启动编号那一步已经做完
    assert world.gate() is Gate.STOPPED and world.watch.known_boot_id == "boot-b"
    assert world.frames() == []


async def test_a_failing_gate_change_leaves_the_baseline_so_the_next_check_retries(world, monkeypatch):
    await world.begin(gate=Gate.RUNNING)
    real = world.modelstate.set_gate
    calls: list[Gate] = []

    async def flaky(gate: Gate, **kwargs: Any) -> Any:
        calls.append(gate)
        if len(calls) == 1:
            raise RuntimeError("账本写不进去")
        return await real(gate, **kwargs)

    monkeypatch.setattr(world.modelstate, "set_gate", flaky)
    world.clock.advance(1000)
    world.restart_engine("boot-b", gate_armed="1")
    await world.watch.tick()
    assert world.gate() is Gate.RUNNING and world.watch.known_boot_id == "boot-a"    # 闸没关成：基线不动
    assert world.alerts("engine_restarted") == []
    assert await world.watch.boot_changed() is True                                  # 写入器这段时间仍强制写 stopped
    await settle(world)
    assert world.gate() is Gate.STOPPED and world.watch.known_boot_id == "boot-b"


async def test_concurrent_ticks_run_one_after_another(world):
    await world.begin()
    world.engine.add_position("EUL/USDT", "long")
    world.engine.add_order(order_row_open("EUL/USDT", client_order_id="o-1"))
    world.beat()
    await asyncio.gather(world.watch.tick(), world.watch.tick(), world.watch.tick())
    assert len(world.of(PositionChanged)) == 1 and len(world.of(OrderStateChanged)) == 1   # 没有交错、没有重复


# ====================================================================== P4 §4.1：stop()


def count_reads(world: World) -> list[int]:
    """记下之后每一次读账本快照（读取器的 ``snapshot``）。"""
    calls: list[int] = []
    real = world.reader.snapshot

    def counting():
        calls.append(world.clock.now_ms())
        return real()

    world.reader.snapshot = counting
    return calls


async def test_p4_stop_cancels_the_queued_check(world):
    await world.begin(gate=Gate.RUNNING)
    world.clock.advance(1000)
    world.restart_engine("boot-b")
    assert await world.watch.boot_changed() is True                                  # 排了一次检查，还没开始做
    pending = world.watch._scheduled
    assert pending is not None and not pending.done()

    assert await world.watch.stop() is None
    assert pending.cancelled()
    assert world.gate() is Gate.RUNNING and world.watch.known_boot_id == "boot-a"    # 被取消的检查什么都没做
    assert world.notifier.alerts == [] and world.events == []


async def test_p4_after_stop_tick_reads_nothing_and_leaves_the_gate_alone(world):
    await world.begin(gate=Gate.RUNNING)
    await world.watch.stop()
    reads = count_reads(world)
    written_ms = world.settings()["written_ms"]
    world.clock.advance(70_000)                                                      # 引擎失联、又重启了
    world.restart_engine("boot-b")
    world.forget()

    await world.watch.tick()

    assert reads == []
    assert world.gate() is Gate.RUNNING and world.watch.known_boot_id == "boot-a"
    assert world.settings()["written_ms"] == written_ms                              # 没有让写入器重写
    assert world.notifier.alerts == [] and world.events == []
    assert (world.watch.link, world.watch.reason) == ("ok", None)                    # 链路状态停在停之前的那一次


async def test_p4_after_stop_boot_changed_still_compares_but_schedules_nothing(world):
    await world.begin(gate=Gate.RUNNING)
    await world.watch.stop()
    assert await world.watch.boot_changed() is False                                 # 和基线相同
    world.clock.advance(1000)
    world.restart_engine("boot-b")
    assert await world.watch.boot_changed() is True                                  # 照常比较、返回真
    assert world.watch._scheduled is None                                            # 但不排检查
    assert world.gate() is Gate.RUNNING


async def test_p4_stop_waits_for_the_running_check_drops_a_queued_tick_and_can_be_repeated(world):
    await world.begin()
    reads = count_reads(world)
    await world.watch._lock.acquire()                                                # 当作一次检查正在做
    queued = asyncio.ensure_future(world.watch.tick())                               # 排在锁后面的那一次
    stopping = asyncio.ensure_future(world.watch.stop())
    await asyncio.sleep(0.05)
    assert not stopping.done() and not queued.done()                                 # 等检查锁空出来
    world.watch._lock.release()
    await asyncio.wait_for(asyncio.gather(stopping, queued), timeout=50)
    assert reads == []                                                               # 排着的那一次停了就不做
    assert await world.watch.stop() is None                                          # 可以重复调用
    assert not world.watch._lock.locked()


# ====================================================================== P4 §4.4：启动宽限


async def first_check_after(world: World, *, lost_ms: int = 0, hide: bool = False) -> None:
    """照内核的启动顺序做第一次检查；之前让引擎的心跳旧 ``lost_ms`` 毫秒，或者让账本读不到。然后清掉记下的东西。"""
    await world.modelstate.load()
    await world.writer.write_now()
    world.clock.advance(lost_ms)
    if hide:
        world.layout.pointer.unlink()
    await world.watch.start()
    world.forget()


async def test_p4_a_lost_engine_at_start_is_reported_once_after_the_start_grace(world):
    assert watch_module.ENGINE_START_GRACE_MS == 120_000
    await first_check_after(world, lost_ms=65_000)
    assert world.watch.link == "lost" and world.kinds() == []                       # 第一次判定：不告警
    first = world.clock.now_ms()

    world.clock.advance(60_000)
    await world.watch.tick()
    assert world.watch.link == "lost" and world.kinds() == []                       # 宽限内：不告警
    world.clock.advance(59_999)
    await world.watch.tick()
    assert world.kinds() == []

    world.clock.advance(1)                                                           # 满宽限、仍是 lost：补发一次
    await world.watch.tick()
    assert world.clock.now_ms() - first == 120_000
    lost = world.alerts("engine_lost")
    assert len(lost) == 1 and world.kinds() == ["engine_lost"]
    assert lost[0]["level"] is AlertLevel.CRITICAL and lost[0]["dedupe_key"] == "engine_lost:boot-a"
    assert lost[0]["message"] == ("引擎心跳已 185 秒没有更新（最后一次 2026-12-02 20:00:05 UTC）。"
                                  "引擎可能已经停止：不会再新开仓；已有持仓只剩交易所上已挂出的止损单在保护")
    assert world.of(StreamStatusChanged) == []                                       # 状态没有变

    world.forget()
    world.clock.advance(10_000)
    await world.watch.tick()                                                         # 只补发这一次
    world.clock.advance(200_000)
    await world.watch.tick()
    assert world.kinds() == [] and world.of(StreamStatusChanged) == []


async def test_p4_an_engine_that_comes_up_within_the_grace_raises_only_engine_connected(world):
    await first_check_after(world, lost_ms=65_000)
    world.clock.advance(30_000)
    world.engine.heartbeat(world.clock.now_ms())                                     # 引擎起来了
    await world.watch.tick()
    assert world.kinds() == ["engine_connected"] and world.alerts("engine_lost") == []
    assert world.of(StreamStatusChanged) == [StreamStatusChanged(state="connected", reason="",
                                                                 at_ms=world.clock.now_ms())]
    world.forget()
    world.clock.advance(100_000)                                                     # 过了宽限，又失联：照常按变化告警一次
    await world.watch.tick()
    assert world.kinds() == ["engine_lost"] and len(world.of(StreamStatusChanged)) == 1
    world.forget()
    world.clock.advance(150_000)
    await world.watch.tick()
    assert world.kinds() == []                                                       # 宽限的补发不会再来


async def test_p4_a_missing_ledger_at_start_is_reported_once_after_the_start_grace(world):
    await first_check_after(world, hide=True)
    assert (world.watch.link, world.watch.reason) == ("missing", "pointer_missing") and world.kinds() == []
    world.clock.advance(119_999)
    await world.watch.tick()
    assert world.kinds() == []
    world.clock.advance(1)
    await world.watch.tick()
    gone = world.alerts("engine_ledger_unavailable")
    assert len(gone) == 1 and world.kinds() == ["engine_ledger_unavailable"]
    assert gone[0]["level"] is AlertLevel.WARNING
    assert gone[0]["dedupe_key"] == "engine_ledger_unavailable:pointer_missing"
    assert gone[0]["message"] == "读不到引擎账本（pointer_missing）：持仓、订单、逐笔暂时显示不出来"
    assert world.of(StreamStatusChanged) == []
    world.forget()
    world.clock.advance(120_000)
    await world.watch.tick()
    assert world.kinds() == []


async def test_p4_a_change_from_missing_to_lost_within_the_grace_is_a_normal_change(world):
    await first_check_after(world, lost_ms=65_000, hide=True)
    pointer_back = world.clock.now_ms()
    write_pointer(world.bridge_dir, boot_id="boot-a")                                # 账本又读得到了，心跳还是旧的
    world.clock.advance(10_000)
    await world.watch.tick()
    assert world.watch.link == "lost" and world.kinds() == ["engine_lost"]           # 状态变化：照常告警
    assert [event.state for event in world.of(StreamStatusChanged)] == ["interrupted"]
    world.forget()
    world.clock.advance(pointer_back + 200_000 - world.clock.now_ms())
    await world.watch.tick()
    assert world.kinds() == []                                                       # 宽限的记号已经清掉，不再补发

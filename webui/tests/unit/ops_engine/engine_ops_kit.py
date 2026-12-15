"""引擎模式操作测试的帮手：真的账本、模型状态、操作登记、写入器、指令通道、读取器、监视，加桥接帮手里的假引擎。

- ``engine_world(tmp_path, ...)``：上下文，给出 ``World``。里面的东西照引擎模式的装配接好（门面、监视、写入器的
  ``boot_guard``、``OpsDeps.engine`` / ``engine_tasks``、``EngineCloseAll``、``EngineSwitch``），只是没有内核和调度。
- 引擎一侧是 ``tests/unit/bridge/bridge_kit.py`` 建在 ``tmp_path`` 里的假账本、指向文件和 ``FakeEngine``（读指令、写回执）。
- 时钟是 ``ManualClock``；等回执用真实时间，所以 ``deps.wait_s`` 缩到 1 秒以内。
- 真实时间上不设紧的上界（这台主机吃紧时线程里的读写可能很慢）。两种确定的走法：
  1. 缺省：假引擎「当场回」（指令一写出就处理，回执在内核第一次看的时候已经在了），``EngineTasks`` 的同步等待给得很宽
     （``SETTLED_S``，任务一结束就返回，等不满），接口答的一定是终态；
  2. 要看「先答进行中」的用例：``engine_world(tmp_path, sync_wait_s=BRIEF_S)``，脚本里让假引擎晚回（``delay_s``）或不回（``silent``）。
- 测试不导入引擎的任何模块，也不把 ``position_id`` 当成一笔仓存续期内的不变量。
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator

from dmr_kernel.bridge import EngineBridge, bridge_layout, command_op_id, position_id
from dmr_kernel.bridge import writer as writer_module
from dmr_kernel.bridge.watch import EngineWatch
from dmr_kernel.bridge.writer import BridgeWriter, CommandChannel, WatchlistSource
from dmr_kernel.core.clock import ManualClock
from dmr_kernel.core.events import Event, EventBus, OperationProgress
from dmr_kernel.core.modelstate import ModelStateService
from dmr_kernel.core.types import Gate, Instrument, Model, OpLock
from dmr_kernel.ledger import repo_audit
from dmr_kernel.ledger.engine_reader import EngineReader
from dmr_kernel.ops import close_all as close_all_module
from dmr_kernel.ops.close_all import EngineCloseAll
from dmr_kernel.ops.close_one import CloseOne
from dmr_kernel.ops.common import Caller, EngineTasks, OpsDeps
from dmr_kernel.ops.operations import Operations
from dmr_kernel.ops.partial_close import PartialClose
from dmr_kernel.ops.startstop import StartStop
from dmr_kernel.ops.switch import EngineSwitch
from tests.support.ledger import temp_ledger
from tests.unit.bridge.bridge_kit import T0, FakeEngine, make_engine, read_json, write_pointer
from tests.unit.listsync.listsync_world import FakeNotifier

D = Decimal
NOW = T0 + 5000
KERNEL_BOOT = "k" + "cd" * 16
SETTLED_S = 5.0             # EngineTasks 同步等待的缺省值：只是上界，任务一结束就返回（生产是 2 秒）
BRIEF_S = 0.05              # 要看「先答进行中」时用的同步等待
WAIT_S = 0.9                # deps.wait_s：等回执的时长（生产是 60 秒）。内核每秒才看一次回执：晚回的用例要等满这么久

DEFAULT_CONFIG: dict[str, Any] = {
    "trade_notional_usdt": D("10"), "timeframe_short": "30m", "timeframe_long": "2h", "max_symbols": 30,
    "reauth_window_s": 300, "switch_preview_ttl_s": 60, "close_all_timeout_s": 120, "switch_settle_s": 10,
    "ex_close_min_notional_exempt": True,
    "engine_capital_usdt": None, "engine_leverage_cap": D("10"), "trade_notional_max_usdt": D("100"),
    "engine_live_confirm": False, "engine_long_program": False,
    # 第二阶段（§4.4「夹具补键」）：四个新配置项的缺省值
    "trade_notional_by_symbol": {}, "engine_expected_leverage_max": None, "engine_expected_margin_mode": None,
    "engine_expected_multi_assets": None,
}


class RulesBox:
    """名单判定用的合约清单替身：``all()`` 是空的（这些测试不关心名单）。"""

    def all(self) -> list:
        return []


class FakeRules:
    """操作用的合约规则替身：``get(symbol)`` 返回登记过的合约，没登记是 None。"""

    def __init__(self) -> None:
        self.items: dict[str, Instrument] = {}

    def add(self, symbol: str, *, step: str = "1", min_notional: str = "5", market_step: str | None = None) -> None:
        self.items[symbol] = Instrument(
            symbol=symbol, base=symbol[:-4], quote="USDT", contract_type="PERPETUAL", status="TRADING",
            tick_size=D("0.0001"), step_size=D(step), min_qty=D(step), min_notional=D(min_notional),
            market_step_size=D(market_step) if market_step is not None else None)

    def get(self, symbol: str) -> Instrument | None:
        return self.items.get(symbol)


class World:
    def __init__(self, tmp_path: Path, ledger: Any, clock: ManualClock, *, sync_wait_s: float = SETTLED_S,
                 wait_s: float | None = WAIT_S) -> None:
        self.clock = clock
        self.ledger = ledger
        self.bus = EventBus()                 # 不启动：订阅者不会被调到，写入只由操作自己触发，测试因此是确定的
        self.events: list[Event] = []
        publish = self.bus.publish
        self.bus.publish = lambda event: (self.events.append(event), publish(event))[1]   # 记下发布过的每个事件
        self.notifier = FakeNotifier()
        self.bridge_dir = tmp_path / "bridge"
        self.engine_ledger = make_engine(self.bridge_dir, heartbeat_ms=NOW)
        self.layout = bridge_layout(self.bridge_dir)
        self.config: dict[str, Any] = dict(DEFAULT_CONFIG)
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
        self.facade.watch = self.watch                       # 装配层的两句
        self.writer.boot_guard = self.watch.boot_changed
        self.operations = Operations(ledger, self.clock, self.bus)
        self.rules = FakeRules()
        self.tasks = EngineTasks(sync_wait_s=sync_wait_s)
        self.deps = OpsDeps(clock=self.clock, modelstate=self.modelstate, registry=None, operations=self.operations,
                            config_get=self.config.__getitem__, models={}, coordinator=None, adapter=None,
                            rules=self.rules, orders=None, wait_s=wait_s, engine=self.facade,
                            engine_tasks=self.tasks)
        self.startstop = StartStop(self.deps)
        self.close_one = CloseOne(self.deps)
        self.partial = PartialClose(self.deps)
        self.close_all = EngineCloseAll(self.deps, bus=self.bus)
        self.switch = EngineSwitch(self.deps, close_all=self.close_all, bus=self.bus)
        self.fake: FakeEngine | None = None

    # ------------------------------------------------------------ 起步

    async def begin(self, *, gate: Gate = Gate.STOPPED, model: Model | None = None) -> None:
        """照内核的启动顺序：模型状态 → 写入器写第一遍 → 监视做第一次检查。然后清掉记下的事件和告警。"""
        await self.modelstate.load()
        if model is not None and model is not self.modelstate.current().active_model:
            await self.modelstate.set_active_model(model, expected_version=self.modelstate.current().version,
                                                   operator="test", op_id="seed-model")
            self.engine_ledger.set_state("model", model.value)
        if gate is Gate.RUNNING:
            await self.modelstate.set_gate(Gate.RUNNING, reason="测试：开闸")
        await self.writer.write_now()
        await self.watch.start()
        self.forget()

    def forget(self) -> None:
        self.events.clear()
        self.notifier.alerts.clear()

    def start_fake(self, script: dict[str, Any] | None = None, *, inline: bool = True, **kwargs: Any) -> FakeEngine:
        """起假引擎（读指令、写回执；用完调 ``close()`` 停掉）。

        ``inline``：内核每写出一条指令，假引擎当场看一次指令目录（脚本没让它晚回、不回的就立刻有回执），
        这样「有回执」的用例不靠真实时间碰运气。晚回的、不回的仍由它自己的协程每 0.05 秒处理。"""
        fake = self.fake = FakeEngine(self.bridge_dir, now_ms=self.clock.now_ms, script=script, **kwargs).start()
        if inline:
            send = self.commands.send

            async def send_then_poll(**command: Any):
                sent = await send(**command)
                fake.poll_once()
                return sent

            self.commands.send = send_then_poll
        return fake

    async def close(self) -> None:
        if self.fake is not None:
            await self.fake.stop()
        await self.tasks.stop()

    # ------------------------------------------------------------ 引擎一侧

    def position(self, symbol: str = "EUL/USDT", side: str = "long", **cols: Any) -> int:
        """往假的引擎账本里放一笔持仓，返回它在内核里的编号。

        顺带把时钟拨过 1 秒：门面的快照缓存按注入的时钟算新旧，``ManualClock`` 不走时缓存不会过期。"""
        self.engine_ledger.add_position(symbol, side, **cols)
        self.clock.advance(1000)
        return position_id(cols.get("program", "short"), symbol, side, cols.get("entry_ms", T0))

    def account(self, *, untracked: Any = (), anomalies: Any = (), **cols: Any) -> None:
        """引擎写一条账户快照（``untracked`` 是「账户里有、引擎没有记录」的清单）。同样把时钟拨过 1 秒。"""
        self.engine_ledger.add_account_snapshot(ts_ms=self.clock.now_ms(), untracked=untracked, anomalies=anomalies,
                                                **cols)
        self.clock.advance(1000)

    def lose_engine(self, ms: int = 70_000) -> None:
        """引擎失联：过 ``ms`` 毫秒而没有新的心跳（账本读得到，链路是 lost）。"""
        self.clock.advance(ms)

    def hide_ledger(self) -> None:
        """引擎账本读不到：删掉指向文件（原因码 pointer_missing）。"""
        os.unlink(self.layout.pointer)

    def restart_engine(self, boot_id: str, **state: Any) -> None:
        """引擎重启：账本里的启动编号、指向文件都换成新的，心跳是现在。"""
        now = self.clock.now_ms()
        self.engine_ledger.start(boot_id=boot_id, started_ms=now, heartbeat_ms=now, **state)
        write_pointer(self.bridge_dir, boot_id=boot_id, started_ms=now)

    # ------------------------------------------------------------ 看结果

    def settings(self) -> dict:
        return read_json(self.layout.settings)

    def gate(self) -> Gate:
        return self.modelstate.current().gate

    def locks(self) -> frozenset[OpLock]:
        return self.modelstate.current().op_locks

    def command_names(self) -> list[str]:
        """指令目录和归档目录里的指令文件名（不含临时文件），按名字排序。"""
        names: list[str] = []
        for directory in (self.layout.commands, self.layout.commands_done):
            if directory.is_dir():
                names += [name for name in os.listdir(directory) if name.endswith(".json") and not name.startswith(".")]
        return sorted(names)

    def sent(self) -> list[dict]:
        """写出过的全部指令（含已被假引擎归档的），按序号排序。"""
        found: list[tuple[str, dict]] = []
        for directory in (self.layout.commands, self.layout.commands_done):
            if not directory.is_dir():
                continue
            for name in os.listdir(directory):
                if name.endswith(".json") and not name.startswith("."):
                    found.append((name, read_json(directory / name)))
        return [command for _, command in sorted(found)]

    def temp_files(self) -> list[str]:
        return [name for name in os.listdir(self.layout.commands) if name.endswith(".tmp")]

    def progress(self, op_id: str) -> list[str]:
        """这个操作发过的 operation 帧（事件 ``OperationProgress``）的状态，按先后。"""
        return [event.status for event in self.events if isinstance(event, OperationProgress) and event.op_id == op_id]

    def alerts(self, kind: str) -> list[dict]:
        return [alert for alert in self.notifier.alerts if alert["kind"] == kind]

    async def op(self, op_id: str):
        return await self.operations.get(op_id)

    async def finished(self, op_id: str):
        """等这个操作的后台任务结束，返回操作记录。"""
        await self.tasks.wait(op_id)
        return await self.operations.get(op_id)

    async def audits(self, action: str) -> list:
        """这种动作的审计记录，按先后。"""
        return list(reversed(await self.ledger.read(repo_audit.recent, action=action)))

    async def reasons(self, action: str = "model_state.gate") -> list[str]:
        """这种动作的审计记录里写的原因（模型状态的审计把原因放在 ``after["reason"]``），按先后。"""
        return [str((row.after or {}).get("reason", "")) for row in await self.audits(action)]

    # ------------------------------------------------------------ 调用方

    def cli(self) -> Caller:
        return Caller.cli()

    def session(self, *, operator: str = "alice", session_id: int = 7, seat: bool = True,
                checked: bool = True, role: str | None = "developer") -> Caller:
        """会话：默认持有席位、刚校验过口令，角色缺省是项目总开发师（P4 约定 §13.0 N8）。"""
        return Caller(operator=operator, session_id=session_id, is_session=True, holds_seat=seat,
                      reauth_ms=self.clock.now_ms() if checked else None, role=role)


@contextmanager
def engine_world(tmp_path: Path, **kwargs: Any) -> Iterator[World]:
    clock = ManualClock(NOW)
    with temp_ledger(tmp_path, clock) as ledger:
        world = World(tmp_path, ledger, clock, **kwargs)
        close_all_module.install(world.close_all)      # 引擎模式的装配做的事：/ops/stop 带 close_all 时用它
        try:
            yield world
        finally:
            close_all_module.install(None)
            world.engine_ledger.close()


def fail_writes(monkeypatch, *, settings: bool = False, commands: bool = False) -> None:
    """让设置文件、或指令文件写不进去（``OSError``）；别的文件照常写。"""
    real = writer_module.atomic_write_json

    def failing(path: Any, obj: Any) -> None:
        path = Path(path)
        if (settings and path.name == "settings.json") or (commands and path.parent.name == "commands"):
            raise OSError(28, "No space left on device")
        real(path, obj)

    monkeypatch.setattr(writer_module, "atomic_write_json", failing)


def cid(op_id: str) -> str:
    """内核的操作号 → 指令文件里的操作号。"""
    return command_op_id(op_id)

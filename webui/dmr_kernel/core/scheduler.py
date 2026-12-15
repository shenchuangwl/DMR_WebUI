"""任务装配（第 7 层）：``build_kernel`` 把全部组件接在一起，``Kernel.start`` 按顺序启动，``run_kernel`` 是生产入口。

**启动顺序**（``Kernel.start``，规格 M1-波次5 第 1.1 节与 3.2 节）::

    加载配置、模型状态、登记簿、风控闸 → 总线与各订阅者（登记簿、意图、入账、风控闸、协调者、保护单管理、守护）
    → 调度器与「恢复之前」的两个作业（心跳先写一次；数据流判活）→ 刷新合约清单 → 控制接口（uvicorn 作为本循环的一个任务）
    → 重启恢复（``core.recovery``，由 ``recovery_factory`` 造；缺省延迟导入 ``Recovery``）→ 其余定时作业与「上限快照刷新」反应。

**M2 操作服务**：构造时按 ``ApiContext`` 建一套操作服务（``api.routes_ops.build_ops_services``，放进 ``app.state.ops_services``），
一键全平 ``ops.close_all.CloseAll`` 与切换 ``ops.switch.Switch`` 共用它的 ``OpsDeps``，用真实的意图服务、总线、崩溃点，
这一对放进 ``app.state.bulk_ops``（``ops.switch.BulkOps``）。启动时（订阅者之后）``ops.close_all.install(close_all)``
（``/ops/stop`` 带 close_all 用）并 ``switch.start()``；作业 ``close_all_tick``（恢复之后注册，每 ``CLOSE_ALL_TICK_S`` 秒）
调 ``close_all.tick()``；关停第一步撤下（``switch.stop()``，并在仍是本内核的实例时 ``install(None)``）。

恢复期间控制接口可用；其余定时作业在恢复返回之后才注册（避免与恢复里的全量对账并发）。守护在恢复之前订阅：恢复里会立刻起账户数据流，
订阅晚了会漏掉首次建流失败的「中断」事件（守护的 ``startup`` 对「订阅在前」是安全的：还没收到过数据流状态时照常重置）。

**关停顺序**（报告 4.4，``core.lifecycle.Lifecycle`` 的五个阶段）::

    stop_accepting      控制接口不再受理改变状态的请求；调度器停止触发新作业
    drain_intents       保护单管理停；协调者停（等在途意图到终态，最多 shutdown_drain_s 秒）
    close_stream        等在途作业收尾后关调度器；数据流停；总线排空；守护停
    close_exchange      适配层 close
    checkpoint_close_db 控制接口停；各订阅者退订；告警器停；总线停；账本检查点后关库；最后释放旧入口的锁

交易所侧的保护单不撤：关停过程不向交易所发任何写请求。整个关停另有期限（``stop_deadline_s``，小于守护脚本给的 30 秒）：
到点就不再等，只做最后两件小事（账本关库、释放旧入口的锁），其余交给下次启动的恢复。

**写权限令牌**：``build_kernel`` 只创建一张 ``WriteCapability("coordinator")``，交给协调者（出示）和适配层（出口比对），别处都拿不到。

**分层说明**：``api`` 与本模块同为第 7 层，按分层表互相不能静态导入，所以控制接口的几样东西（ApiContext、create_app、
write_local_token、日志抹令牌）经 ``importlib`` 按名字取（见 ``_api``）。把本模块挪到 ``api`` 之上后可改成普通导入。

**引擎模式**（``DMR_ENV=engine``）：交易由 bit/ 多币种引擎做，内核不装配自己的交易部件，只写桥接文件、只读引擎账本、
把操作换成指令。入口只有两处判断（``refusal_reason``、``build_kernel``），其余都在文件后半的「引擎模式」一节
（``EngineKernel``、``_build_engine_kernel``、``_assemble_engine``）；别的环境走不到那里。
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
import os
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import uvicorn
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.schedulers.base import STATE_RUNNING
from apscheduler.triggers.base import BaseTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger

from dmr_kernel.alerts.heartbeat import Heartbeat
from dmr_kernel.alerts.notifier import Notifier
from dmr_kernel.core.clock import Clock, SystemClock, floor_to_interval, interval_ms
from dmr_kernel.core.config import ConfigStore
from dmr_kernel.core.coordinator import Coordinator
from dmr_kernel.core.crashpoints import CrashRegistry
from dmr_kernel.core.events import (
    ConfigChanged,
    EventBus,
    IntentStateChanged,
    OrderStateChanged,
    PositionChanged,
    PositionClosed,
    PositionRegistered,
)
from dmr_kernel.core.guard import Guard, LegacyMutex, legacy_runtime_dir
from dmr_kernel.core.ingest import Ingest
from dmr_kernel.core.intents import IntentService
from dmr_kernel.core.lifecycle import KernelLockError, Lifecycle, acquire_kernel_lock
from dmr_kernel.core.limits import Limits
from dmr_kernel.core.modelstate import ModelStateService
from dmr_kernel.core.orders import OrderService
from dmr_kernel.core.protection import Protection
from dmr_kernel.core.reconcile import Reconciler
from dmr_kernel.core.registry import Registry
from dmr_kernel.core.riskgate import RiskGate
from dmr_kernel.core.types import AlertLevel, Environment, Model
from dmr_kernel.exchange.adapter import AccountStream, ExchangeAdapter, WriteCapability
from dmr_kernel.exchange.rules import InstrumentRules
from dmr_kernel.exchange.standin import StandinAdapter
from dmr_kernel.exchange.transport import HttpTransport, Transport
from dmr_kernel.ledger.repo_registry import EXTERNAL_ADJUST
from dmr_kernel.ledger.writer import Ledger
from dmr_kernel.marketdata.candles import CandleService
from dmr_kernel.marketdata.clock import ServerClock
from dmr_kernel.models.base import TradingModel
from dmr_kernel.models.m1_strategy import StrategyModel, StrategyService
from dmr_kernel.models.m2_takeover import TakeoverModel, TakeoverService
from dmr_kernel.models.m3_reserved import ReservedModel
from dmr_kernel.ops import close_all as close_all_module
from dmr_kernel.ops.close_all import CloseAll
from dmr_kernel.ops.common import OpsWiring
from dmr_kernel.ops.config_ops import ConfigOps
from dmr_kernel.ops.operations import Operations
from dmr_kernel.ops.switch import BulkOps, Switch
from dmr_kernel.ops.takeover_ops import TakeoverOps
from dmr_kernel.settings import Settings

log = logging.getLogger(__name__)

__all__ = [
    "JOB_NAMES", "BarCloseTrigger", "Kernel", "KernelError", "StartRefused", "UTC", "bar_close_trigger",
    "build_kernel", "last_closed_bar_open_ms", "refusal_reason", "run_kernel",
]

UTC = timezone.utc
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

# 规格 3.2 的 17 个作业名，加上 M2 的 close_all_tick（注册进调度器时也用它做作业号）
JOB_NAMES = (
    "stream_liveness", "resolve_unknown", "expire_intents", "reconcile_positions", "reconcile_orders",
    "backfill_trades", "backfill_income", "guard_periodic", "bar_close_short", "bar_close_long", "server_time",
    "rules_refresh", "heartbeat", "seat_expiry", "protection_tick", "ledger_backup", "ledger_checkpoint",
    "close_all_tick",
)
BEFORE_RECOVERY = ("heartbeat", "stream_liveness")  # 恢复之前就开始的两个作业

# 固定的间隔（秒）；对账与心跳的间隔取配置（apply=restart：启动时读一次）
STREAM_LIVENESS_S = 5
SHORT_TASK_S = 5  # 未知订单回查、意图过期、席位到期
PROTECTION_TICK_S = 2  # 保护单管理要求至少每 2 秒一次（T0.18）
CLOSE_ALL_TICK_S = 2  # 一键全平里状态未知而暂停的持仓，到期（partial_close_pause_s）后恢复托管
MINUTE_S = 60
HOUR_S = 3600

RULES_RETRY_S = 30  # 启动时读不到合约清单：30 秒后再试，不干等一小时
RECENT_MS = 10 * 60_000  # 「近期意图」的窗口：终态不久的意图，成交回报可能还在路上
MAX_DRAIN_S = 15  # 关停时等在途意图的上限（配置最大 60 秒，但守护脚本只给 30 秒）
DRAIN_MARGIN_S = 5  # 总的排空预算比协调者自己的等待多留的余量（让它先自己超时、取消、收尾）
HOOK_TIMEOUT_S = 6.0  # 关停里除排空之外每一步的时限
STOP_DEADLINE_S = 25.0  # 整个关停的期限（守护给 30 秒）
JOB_QUIESCE_S = 3.0  # 关调度器前等在途作业收尾
BUS_DRAIN_S = 3.0
HTTP_START_TIMEOUT_S = 15.0
HTTP_STOP_TIMEOUT_S = 5.0
HTTP_GRACEFUL_S = 3  # uvicorn 关停时等连接收尾
LAST_RESORT_S = 3.0
WAL_ALERT_BYTES = 64 * 1024 * 1024  # 检查点做完之后 WAL 文件还有这么大：有读事务一直没结束，截不断它（报告 4.4「WAL 文件过大时告警」）

# 数量有变化的持仓变化（其余如移动止损、清理旧止损、移交止损不值得每次都对一遍账）
QUANTITY_CAUSES = frozenset({"fill", "qty_change", EXTERNAL_ADJUST})


class KernelError(RuntimeError):
    """装配或启动失败（中文原因）。"""


class StartRefused(KernelError):
    """按设计拒绝启动（本轮只允许替身环境）。"""


def refusal_reason(settings: Settings) -> str | None:
    """能启动返回 None，否则返回拒绝的原因。本轮只实现替身环境。"""
    if settings.environment in (Environment.STANDIN, Environment.ENGINE):
        return None
    return (f"本轮只能在替身环境（DMR_ENV=standin）下运行内核，当前环境是 {settings.environment.value}："
            "Binance 私有接口要在接入 Demo Trading 时实现，在那之前拒绝启动")


# ---------------------------------------------------------------- K 线作业的触发时刻


class BarCloseTrigger(BaseTrigger):
    """每个周期收盘后 ``delay_s`` 秒触发：UTC 纪元对齐（15 分钟 = 每刻钟的整点 + 延迟），与本机时区无关。
    整数微秒运算，不走浮点；取到的触发时刻永远在 ``now`` 及之后、并且严格晚于上一次。"""

    def __init__(self, timeframe: str, delay_s: int) -> None:
        if isinstance(delay_s, bool) or not isinstance(delay_s, int) or not 0 <= delay_s <= HOUR_S:
            raise ValueError(f"K 线延迟必须是 0 到 {HOUR_S} 的整数秒：{delay_s!r}")
        self.timeframe = timeframe
        self.delay_s = delay_s
        self.timezone = UTC
        self._interval_us = interval_ms(timeframe) * 1000  # 周期不认识会抛 ValueError
        self._delay_us = delay_s * 1_000_000

    def get_next_fire_time(self, previous_fire_time: datetime | None, now: datetime) -> datetime:
        floor_us = (now - EPOCH) // timedelta(microseconds=1)
        if previous_fire_time is not None:
            floor_us = max(floor_us, (previous_fire_time - EPOCH) // timedelta(microseconds=1) + 1)
        index = -((self._delay_us - floor_us) // self._interval_us)  # 向上取整：第一个不早于 floor 的边界
        return EPOCH + timedelta(microseconds=index * self._interval_us + self._delay_us)

    def __str__(self) -> str:
        return f"bar_close[{self.timeframe}+{self.delay_s}s UTC]"

    def __repr__(self) -> str:
        return f"<BarCloseTrigger timeframe={self.timeframe!r} delay_s={self.delay_s}>"


def bar_close_trigger(timeframe: str, delay_s: int) -> BarCloseTrigger:
    return BarCloseTrigger(timeframe, delay_s)


def last_closed_bar_open_ms(now_ms: int, timeframe: str, delay_s: int) -> int:
    """现在（扣掉取数延迟）最近一根已收盘的 K 线的开盘时间：边界收盘后 ``delay_s`` 秒才算那一根「该取了」。"""
    step = interval_ms(timeframe)
    return floor_to_interval(now_ms - delay_s * 1000, timeframe) - step


# ---------------------------------------------------------------- 与 api 的接缝


def _api(name: str) -> Any:
    """取 ``dmr_kernel.api.<name>``。api 与本模块同为第 7 层，分层检查不许静态互相导入，所以按名字动态取。"""
    return importlib.import_module(f"dmr_kernel.api.{name}")


def _default_recovery_factory() -> Callable[..., Any]:
    """缺省的恢复工厂：``core.recovery.Recovery``。延迟到启动时才导入（它由另一个任务开发，装配的测试一律传假恢复）。"""
    return importlib.import_module("dmr_kernel.core.recovery").Recovery


class _KernelServer(uvicorn.Server):
    """不让 uvicorn 接管 SIGTERM/SIGINT：终止信号归 ``Lifecycle``，否则它会先把控制接口关掉，打乱 4.4 的关停顺序。"""

    @contextlib.contextmanager
    def capture_signals(self):  # type: ignore[override]
        yield


# ---------------------------------------------------------------- 内核


@dataclass(eq=False, repr=False)
class Kernel:
    """装配好的内核。``start``/``stop`` 一次性：停止之后要重新装配（协调者是一次性对象）。"""

    settings: Settings
    clock: Clock
    bus: EventBus
    ledger: Ledger
    crash: CrashRegistry
    adapter: ExchangeAdapter
    stream: AccountStream | None
    notifier: Notifier
    heartbeat: Heartbeat
    config: ConfigStore
    modelstate: ModelStateService
    registry: Registry
    intents: IntentService
    orders: OrderService
    ingest: Ingest
    riskgate: RiskGate
    limits: Limits
    rules: InstrumentRules
    server_clock: ServerClock
    candles: CandleService
    coordinator: Coordinator
    reconciler: Reconciler
    protection: Protection
    legacy: LegacyMutex
    guard: Guard
    models: dict[Model, TradingModel]
    operations: Operations
    config_ops: ConfigOps
    app: Any  # FastAPI（fastapi 只允许在 api 包里导入）
    recovery_result: Any = None  # core.recovery.RecoveryResult；恢复返回之前是 None
    jobs: dict[str, Callable[[], Awaitable[None]]] = field(default_factory=dict)
    scheduler: AsyncIOScheduler | None = None
    lifecycle: Lifecycle | None = None
    stop_deadline_s: float = STOP_DEADLINE_S
    recovery_factory: Callable[..., Any] | None = None
    close_all: CloseAll | None = None  # M2 一键全平（与 switch 一起放在 app.state.bulk_ops）
    switch: Switch | None = None  # M2 模型切换
    takeover: TakeoverService | None = None  # M3 模型 2：识别未登记持仓、归类、自动接管
    takeover_ops: TakeoverOps | None = None  # M3 接管类操作（放进 app.state.takeover_ops）
    listsync: Any = None  # M4 名单同步（listsync.ListSync 或同接口的替身；还没有就是 None）
    m1: StrategyService | None = None  # M4 模型 1：按名单自动开仓、信号平仓与反手、信号注入

    def __post_init__(self) -> None:
        self._phase = "built"  # built → starting → running → stopping → stopped
        self._accepting = True
        self._stop_task: asyncio.Task | None = None
        self._server: uvicorn.Server | None = None
        self._server_task: asyncio.Task | None = None
        self._inflight: set[asyncio.Task] = set()
        self._recent: dict[str, int] = {}  # 合约 → 最近一次意图或订单事件的时间
        self._kick_requested = False
        self._kick_task: asyncio.Task | None = None
        self._reactions: list[Any] = []
        if not self.jobs:
            self.jobs = {name: getattr(self, f"_job_{name}") for name in JOB_NAMES}
        if self.lifecycle is None:
            self.lifecycle = Lifecycle(shutdown_drain_s=MAX_DRAIN_S + DRAIN_MARGIN_S, hook_timeout_s=HOOK_TIMEOUT_S)
        life = self.lifecycle
        life.on_shutdown("stop_accepting", self._hook_stop_accepting, name="stop_accepting")
        life.on_shutdown("stop_accepting", self._hook_ops_stop, name="ops.stop")
        life.on_shutdown("drain_intents", self._hook_protection_stop, name="protection.stop")
        life.on_shutdown("drain_intents", self._hook_coordinator_stop, name="coordinator.stop")
        life.on_shutdown("close_stream", self._hook_quiesce_jobs, name="scheduler.shutdown")
        life.on_shutdown("close_stream", self._hook_stream_stop, name="stream.stop")
        life.on_shutdown("close_stream", self._hook_bus_drain, name="bus.drain")
        life.on_shutdown("close_stream", self._hook_guard_stop, name="guard.stop")
        life.on_shutdown("close_exchange", self._hook_adapter_close, name="adapter.close")
        life.on_shutdown("close_exchange", self._hook_listsync_close, name="listsync.close")
        life.on_shutdown("checkpoint_close_db", self._hook_http_stop, name="http.stop")
        life.on_shutdown("checkpoint_close_db", self._hook_unsubscribe, name="subscribers.stop")
        life.on_shutdown("checkpoint_close_db", self._hook_notifier_stop, name="notifier.stop")
        life.on_shutdown("checkpoint_close_db", self._hook_bus_stop, name="bus.stop")
        life.on_shutdown("checkpoint_close_db", self._hook_ledger_close, name="ledger.close")
        life.on_shutdown("checkpoint_close_db", self._hook_legacy_release, name="legacy.release_all")

    def __repr__(self) -> str:
        return f"Kernel(phase={self._phase!r}, environment={self.settings.environment.value!r})"

    # ================================================================ 启动

    async def start(self, *, serve_http: bool = True, run_jobs: bool = True) -> None:
        """按启动顺序启动。``serve_http=False`` 不起 uvicorn（测试在同一循环里访问 ``kernel.app``）；
        ``run_jobs=False`` 不建调度器、不订阅「上限快照刷新」（测试手动调 ``kernel.jobs[...]``）。
        失败（含恢复失败）时异常原样抛出，已经起来的部分由调用方 ``stop()`` 收尾。"""
        if self._phase != "built":
            if self._phase in ("stopping", "stopped"):
                raise RuntimeError("内核已经停止，不能重新启动：请重新装配一个内核（build_kernel）")
            raise RuntimeError("内核已经启动过（Kernel 是一次性对象）")
        self._phase = "starting"
        # 1 配置与状态（任何 config_get 之前）
        await self.config.load()
        self._apply_config()
        await self.modelstate.load()
        await self.registry.load()
        await self.riskgate.load()
        # 2 总线与各订阅者：登记簿、意图、入账、协调者之后才是保护单管理
        await self.bus.start()
        await self.notifier.start()
        self._reactions.append(self.bus.subscribe((IntentStateChanged, OrderStateChanged), self._on_symbol_event,
                                                  name="scheduler.recent_symbols"))
        await self.registry.start()
        await self.intents.start()
        await self.ingest.start()
        await self.riskgate.start()
        await self.coordinator.start()
        await self.protection.start()
        if self.takeover is not None:
            await self.takeover.start()
        if self.m1 is not None:
            await self.m1.start()
        self._ensure_list_job()
        await self.guard.start()
        await self._start_ops()
        # 3 调度器与「恢复之前」的作业
        if run_jobs:
            await self._start_scheduler()
        # 4 合约清单：协调者算数量、保护单管理取价格步长都要用它
        await self._refresh_rules_at_start()
        # 5 控制接口：恢复期间也可用
        if serve_http:
            await self._start_http()
        # 6 重启恢复；守护的启动自检（恢复第 1 步）读到的持仓模式与交易所限制马上登记给控制接口，不用等第一次周期复核
        self.recovery_result = await self._recover()
        self._note_guard_status()
        # 7 恢复之后：其余定时作业与上限快照的及时刷新
        if run_jobs:
            self._register_jobs_after_recovery()
            self._reactions.append(self.bus.subscribe(
                (PositionRegistered, PositionChanged, PositionClosed), self._on_position_event,
                name="scheduler.limits_refresh"))
            self._reactions.append(self.bus.subscribe(ConfigChanged, self._on_config_changed,
                                                      name="scheduler.config"))
        self._phase = "running"
        log.info("内核已启动：环境 %s，控制接口 %s，定时作业 %s", self.settings.environment.value,
                 f"{self.settings.kernel_host}:{self.settings.kernel_port}" if serve_http else "未起",
                 "已注册" if run_jobs else "未注册")

    async def _start_ops(self) -> None:
        """M2 操作服务：``/ops/stop`` 带 close_all 用的一键全平实例，切换的席位订阅与到期预览清理。"""
        if self.close_all is not None:
            close_all_module.install(self.close_all)
        if self.switch is not None:
            await self.switch.start()

    def _apply_config(self) -> None:
        if not bool(self.config.get("ex_stream_enabled")):
            self.stream = None  # 配置里不用账户数据流：不启动、不判活（Guard 一直是仅轮询降级）
        self.lifecycle.shutdown_drain_s = self._drain_seconds() + DRAIN_MARGIN_S

    def _drain_seconds(self) -> float:
        try:
            return float(min(int(self.config.get("shutdown_drain_s")), MAX_DRAIN_S))
        except RuntimeError:  # 配置还没加载（没启动过就关停）
            return 10.0

    async def rerun_recovery(self) -> Any:
        """重新跑一次重启恢复（``POST /ops/recover`` 用）：结果记进 ``recovery_result`` 并重新登记守护读到的状态。"""
        self.recovery_result = await self._recover()
        self._note_guard_status()
        return self.recovery_result

    async def _recover(self) -> Any:
        factory = self.recovery_factory if self.recovery_factory is not None else _default_recovery_factory()
        recovery = factory(
            settings=self.settings, adapter=self.adapter, stream=self.stream, ledger=self.ledger, bus=self.bus,
            clock=self.clock, config_get=self.config.get, modelstate=self.modelstate, registry=self.registry,
            intents=self.intents, orders=self.orders, ingest=self.ingest, coordinator=self.coordinator,
            reconciler=self.reconciler, protection=self.protection, guard=self.guard, candles=self.candles,
            operations=self.operations, notifier=self.notifier)
        result = await recovery.run()
        if getattr(result, "tradable", True):
            log.info("重启恢复完成（用时 %s 毫秒）", getattr(result, "duration_ms", "?"))
        else:
            problems = "；".join(str(p) for p in getattr(result, "problems", ())) or "未说明"
            log.warning("重启恢复完成，但内核不进入可交易状态：%s", problems)
        return result

    # ------------------------------------------------------------ 合约清单

    async def _refresh_rules_at_start(self) -> None:
        if not await self.rules.refresh(self.adapter):
            log.warning("启动时没有读到合约清单（交易所读不到或清单为空）")
            self._retry_rules_soon()

    def _retry_rules_soon(self) -> None:
        """没有任何旧清单可用时不能干等一小时：安排 30 秒后再试（有调度器才安排；有旧清单就等下一个整点）。"""
        if self.scheduler is None or not self.scheduler.running or self.rules.all():
            return
        self.scheduler.add_job(
            self._tracked("rules_refresh"), DateTrigger(run_date=datetime.now(UTC) + timedelta(seconds=RULES_RETRY_S),
                                                         timezone=UTC),
            id="rules_refresh_retry", name="rules_refresh_retry", max_instances=1, coalesce=True,
            misfire_grace_time=None, replace_existing=True)

    # ------------------------------------------------------------ 控制接口

    def _http_config(self) -> uvicorn.Config:
        """控制接口的 uvicorn 配置：标准库 asyncio（loop="none"：不调 uvloop 的自动选择）、单工作进程、不自动重载、
        回环地址。日志交给内核自己的处理器（log_config=None），访问日志关掉：事件流握手的令牌在查询串里。"""
        settings = self.settings
        return uvicorn.Config(
            self.app, host=settings.kernel_host, port=settings.kernel_port, loop="none", lifespan="on", workers=1,
            reload=False, log_config=None, access_log=False, timeout_graceful_shutdown=HTTP_GRACEFUL_S)

    async def _start_http(self) -> None:
        _api("logsafe").install("uvicorn", "uvicorn.error", "uvicorn.access")  # 令牌抹掉（双保险）
        settings = self.settings
        config = self._http_config()
        server = _KernelServer(config)

        async def serve() -> None:
            try:
                await server.serve()
            except SystemExit as exc:  # uvicorn 起不来（端口被占用等）时 sys.exit(1)
                raise KernelError(f"控制接口没有起来（{settings.kernel_host}:{settings.kernel_port}，退出码 "
                                  f"{exc.code}；端口被占用？详见日志）") from None

        loop = asyncio.get_running_loop()
        self._server = server
        self._server_task = loop.create_task(serve(), name="kernel-http")
        deadline = loop.time() + HTTP_START_TIMEOUT_S
        while not server.started:
            if self._server_task.done():
                self._server_task.result()  # 起不来的原因（KernelError）在这里抛出
                raise KernelError("控制接口提前退出了")
            if loop.time() > deadline:
                raise KernelError(f"控制接口 {HTTP_START_TIMEOUT_S:.0f} 秒内没有起来")
            await asyncio.sleep(0.02)

    # ------------------------------------------------------------ 调度器与作业

    async def _start_scheduler(self) -> None:
        # 调度器每次触发作业都记两行 INFO（开始、成功）；几个 5 秒一档的作业一天就是几十兆日志。出错（ERROR）照常记
        logging.getLogger("apscheduler").setLevel(logging.WARNING)
        self.scheduler = AsyncIOScheduler(timezone=UTC)
        self.scheduler.start()
        await self.jobs["heartbeat"]()  # 第一次心跳马上写：看护方不用等 30 秒
        self._add_interval("heartbeat", int(self.config.get("heartbeat_s")))
        if self.stream is not None:
            self._add_interval("stream_liveness", STREAM_LIVENESS_S)

    def _register_jobs_after_recovery(self) -> None:
        plan = (
            ("resolve_unknown", SHORT_TASK_S),
            ("expire_intents", SHORT_TASK_S),
            ("reconcile_positions", int(self.config.get("reconcile_positions_s"))),
            ("reconcile_orders", int(self.config.get("reconcile_orders_s"))),
            ("backfill_trades", MINUTE_S),
            ("backfill_income", HOUR_S),
            ("guard_periodic", MINUTE_S),
            ("server_time", MINUTE_S),
            ("rules_refresh", HOUR_S),
            ("seat_expiry", SHORT_TASK_S),
            ("protection_tick", PROTECTION_TICK_S),
            ("ledger_backup", HOUR_S),
            ("ledger_checkpoint", HOUR_S),
            ("close_all_tick", CLOSE_ALL_TICK_S),
        )
        for name, seconds in plan:
            self._add_interval(name, seconds)
        for name, trigger in self._bar_triggers().items():
            self._add_job(name, trigger)
        if self.listsync is not None:
            self._add_interval("list_poll", int(self.config.get("list_poll_s")))
            self.scheduler.add_job(  # 启动后马上拉一次，不用等一个间隔
                self._tracked("list_poll"), DateTrigger(run_date=datetime.now(UTC) + timedelta(seconds=1), timezone=UTC),
                id="list_poll_first", name="list_poll_first", max_instances=1, coalesce=True, misfire_grace_time=None,
                replace_existing=True)

    def _bar_triggers(self) -> dict[str, BarCloseTrigger]:
        delay = int(self.config.get("kline_delay_s"))
        return {"bar_close_short": bar_close_trigger(self.config.get("timeframe_short"), delay),
                "bar_close_long": bar_close_trigger(self.config.get("timeframe_long"), delay)}

    def _add_interval(self, name: str, seconds: int) -> None:
        self._add_job(name, IntervalTrigger(seconds=seconds, timezone=UTC))

    def _add_job(self, name: str, trigger: BaseTrigger) -> None:
        # 同一时刻只跑一个实例，错过的触发合并成一次；晚了也要跑（不设宽限），不能因为循环忙了一秒就丢
        self.scheduler.add_job(self._tracked(name), trigger, id=name, name=name, max_instances=1, coalesce=True,
                               misfire_grace_time=None, replace_existing=True)

    def _tracked(self, name: str) -> Callable[[], Awaitable[None]]:
        """调度器跑的函数：记下在途的作业任务，关停时好等它们收尾。作业按名字在触发时才从 ``jobs`` 里取
        （内核起来之后替换 ``jobs[名字]``，调度器也跟着用新的）。"""

        async def run() -> None:
            task = asyncio.current_task()
            self._inflight.add(task)
            try:
                await self.jobs[name]()
            finally:
                self._inflight.discard(task)

        return run

    # ------------------------------------------------------------ 反应：配置变化、持仓变化、近期合约

    def _on_config_changed(self, event: ConfigChanged) -> None:
        """kline_delay_s 是「立即生效」的配置项：下一根 K 线起就按新的延迟取数。"""
        if event.key != "kline_delay_s" or self.scheduler is None or not self.scheduler.running:
            return
        for name, trigger in self._bar_triggers().items():
            if self.scheduler.get_job(name) is not None:
                self.scheduler.reschedule_job(name, trigger=trigger)

    def _on_symbol_event(self, event: IntentStateChanged | OrderStateChanged) -> None:
        self._recent[event.symbol] = max(self._recent.get(event.symbol, 0), event.at_ms)

    def _on_position_event(self, event: PositionRegistered | PositionChanged | PositionClosed) -> None:
        """持仓登记、数量变化、归零之后尽快对一次持仓账，让合约数上限的快照跟上，否则同一根 K 线上完成得快的开仓之后，
        后面的开仓可能短暂越过上限。不在订阅回调里直接对账（对账会等总线排空，回调里等自己），另起任务；
        一阵事件合并成最多两次对账（在途的一次加一次补位）。"""
        if not self._accepting:
            return
        if isinstance(event, PositionChanged) and event.cause not in QUANTITY_CAUSES:
            return
        self._kick_requested = True
        if self._kick_task is None or self._kick_task.done():
            self._kick_task = asyncio.get_running_loop().create_task(self._kick_loop(), name="kernel.limits_refresh")

    async def _kick_loop(self) -> None:
        while self._kick_requested and self._accepting:
            self._kick_requested = False
            try:
                await self.reconciler.reconcile_positions()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("持仓变化后的即时对账失败（定时对账照常进行）")

    async def idle(self, timeout_s: float = 10.0) -> None:
        """等装配自己的后台任务（持仓变化后的即时对账）做完；到点没结束就返回（测试用）。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while True:
            task = self._kick_task
            remaining = deadline - loop.time()
            if task is None or task.done() or remaining <= 0:
                return
            await asyncio.wait({task}, timeout=remaining)

    # ------------------------------------------------------------ 名单同步（M4）

    def set_listsync(self, listsync: Any) -> None:
        """接入名单同步（装配层在 ``listsync.ListSync`` 可用时自动接；测试可以换成满足同样接口的替身）。必须在 ``start`` 之前。"""
        self.listsync = listsync
        deps = getattr(getattr(self.app.state, "ops_services", None), "deps", None)
        if deps is not None:  # 启动自检里「名单有效」
            deps.list_valid = self.list_valid
        self._ensure_list_job()

    def list_valid(self) -> bool:
        if self.listsync is None:
            return False
        return bool(self.listsync.current().valid)

    def _ensure_list_job(self) -> None:
        if self.listsync is not None and "list_poll" not in self.jobs:
            self.jobs["list_poll"] = self._job_list_poll

    async def _job_list_poll(self) -> None:
        try:
            await self.listsync.poll()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("名单拉取出错（下一个间隔再试）")

    # ------------------------------------------------------------ 监控集合与补拉集合

    async def monitored_symbols(self) -> list[str]:
        """K 线要取的合约：全部登记仓（策略仓、混合仓、接管仓）所在的合约 + 有挂单的合约 + 当前有效名单的成员。"""
        found = {rec.symbol for rec in self.registry.registered()}
        found |= {order.symbol for order in await self.orders.non_terminal()}
        if self.m1 is not None:
            found |= self.m1.list_symbols()
        return sorted(found)

    async def tracked_symbols(self) -> list[str]:
        """成交补拉要查的合约：有持仓（登记簿里的和交易所快照里的）、有挂单、有在途意图、近期意图的合约。"""
        now = self.clock.now_ms()
        found = {rec.symbol for rec in self.registry.all_active()}
        found |= {symbol for symbol, _side in self.limits.occupancy(degraded=False, now_ms=now).keys}
        found |= {order.symbol for order in await self.orders.non_terminal()}
        found |= {intent.symbol for intent in await self.intents.non_terminal()}
        for symbol, at_ms in list(self._recent.items()):
            if now - at_ms >= RECENT_MS:
                del self._recent[symbol]
            else:
                found.add(symbol)
        return sorted(found)

    # ================================================================ 作业

    async def _job_stream_liveness(self) -> None:
        if self.stream is not None:
            await self.stream.check_liveness()
            live = getattr(getattr(self.app.state, "services", None), "live", None)
            if live is not None:  # 状态条的「最近一帧」：心跳帧不发事件，取数据流自己记的时间
                live.note_frame(getattr(self.stream, "last_frame_ms", None))

    async def _job_resolve_unknown(self) -> None:
        await self.coordinator.resolve_unknown_orders()

    async def _job_expire_intents(self) -> None:
        await self.intents.expire_due(self.clock.now_ms())

    async def _job_reconcile_positions(self) -> None:
        await self.reconciler.reconcile_positions()

    async def _job_reconcile_orders(self) -> None:
        await self.reconciler.reconcile_orders()

    async def _job_backfill_trades(self) -> None:
        await self.ingest.backfill_trades(await self.tracked_symbols())

    async def _job_backfill_income(self) -> None:
        await self.ingest.backfill_income()

    async def _job_guard_periodic(self) -> None:
        await self.guard.periodic()
        self._note_guard_status()

    def _note_guard_status(self) -> None:
        """周期复核读到的持仓模式与交易所限制没有总线事件，登记给控制接口的实时缓存（/state 据此显示）。读不到的不登记。"""
        live = self.app.state.services.live
        status = self.guard.status()
        mode, mode_ms = status.get("position_mode"), status.get("position_mode_checked_ms")
        if mode in ("hedge", "one_way") and mode_ms is not None:
            live.note_position_mode(mode == "hedge", mode_ms)
        restricted, checked_ms = status.get("restricted"), status.get("restrictions_checked_ms")
        if restricted is not None and checked_ms is not None:
            live.note_restrictions(bool(restricted), tuple(dict(status.get("restriction_detail") or {}).items()),
                                   checked_ms)

    async def _job_bar_close_short(self) -> None:
        await self._bar_close("timeframe_short")

    async def _job_bar_close_long(self) -> None:
        await self._bar_close("timeframe_long")

    async def _bar_close(self, timeframe_key: str) -> None:
        timeframe = self.config.get(timeframe_key)
        bar_open_ms = last_closed_bar_open_ms(self.clock.now_ms(), timeframe, int(self.config.get("kline_delay_s")))
        await self.candles.on_bar_close(timeframe, bar_open_ms, await self.monitored_symbols())

    async def _job_server_time(self) -> None:
        await self.candles.sync_server_time()

    async def _job_rules_refresh(self) -> None:
        if not await self.rules.refresh(self.adapter):
            log.warning("合约清单刷新失败，继续使用旧清单" if self.rules.all() else "合约清单刷新失败，目前没有任何清单可用")
            self._retry_rules_soon()

    async def _job_heartbeat(self) -> None:
        try:
            self.heartbeat.beat()
        except OSError as exc:
            log.error("心跳写入失败：%s", exc)
            self.notifier.raise_alert(AlertLevel.WARNING, "heartbeat_write_failed", f"心跳文件写不进去：{exc}",
                                      dedupe_key="heartbeat_write_failed")

    async def _job_seat_expiry(self) -> None:
        await self.app.state.services.seat.expire_due()

    async def _job_protection_tick(self) -> None:
        await self.protection.tick()
        if self.takeover is not None:  # 模型 2：重试没判成的键、待确认仓的重复提醒（与保护周期同一个节拍）
            await self.takeover.tick()
        if self.m1 is not None:  # 模型 1：等着开仓的反手
            await self.m1.tick()

    async def _job_close_all_tick(self) -> None:
        if self.close_all is not None:
            await self.close_all.tick()

    async def _job_ledger_backup(self) -> None:
        try:
            await self.ledger.backup(self.settings.backup_dir)
        except Exception as exc:
            # 备份悄悄失败，等到要用时才发现一份都没有：除了日志（调度器也会记）还要有告警；异常照常交给调用方
            log.error("账本在线备份失败：%s: %s", type(exc).__name__, exc)
            self.notifier.raise_alert(AlertLevel.WARNING, "ledger_backup_failed",
                                      f"账本在线备份失败（{self.settings.backup_dir}）：{type(exc).__name__}: {exc}",
                                      dedupe_key="ledger_backup_failed")
            raise

    async def _job_ledger_checkpoint(self) -> None:
        await self.ledger.checkpoint()
        size = self._wal_bytes()  # 看检查点之后的大小：截断检查点都截不断，才说明有读事务一直没结束
        if size > WAL_ALERT_BYTES:
            limit_mb = WAL_ALERT_BYTES // (1024 * 1024)
            log.warning("账本的 WAL 文件检查点之后仍有 %.0f MB（超过 %d MB）", size / 1048576, limit_mb)
            self.notifier.raise_alert(
                AlertLevel.WARNING, "ledger_wal_large",
                f"账本的 WAL 文件检查点之后仍有 {size / 1048576:.0f} MB（超过 {limit_mb} MB）：有读事务一直没有结束？",
                dedupe_key="ledger_wal_large")

    def _wal_bytes(self) -> int:
        """账本 WAL 文件现在的大小；文件不存在（连接都关了，SQLite 已删掉它）就是 0。"""
        try:
            return os.stat(f"{self.settings.db_path}-wal").st_size
        except OSError:
            return 0

    # ================================================================ 关停

    def stop_accepting(self) -> None:
        """关停第一步（可重复调用）：控制接口不再受理改变状态的请求，调度器不再触发新作业，持仓变化的即时对账关掉。"""
        self._accepting = False
        self.app.state.accepting = False
        if self.scheduler is not None and self.scheduler.state == STATE_RUNNING:
            self.scheduler.pause()

    async def stop(self) -> None:
        """按 4.4 的顺序关停（见模块说明）。可重复调用、可并发调用；没启动过、启动失败后也能调用，收拾已经起来的部分。"""
        if self._stop_task is None:
            self._stop_task = asyncio.get_running_loop().create_task(self._stop(), name="kernel-stop")
        await asyncio.shield(self._stop_task)

    async def _stop(self) -> None:
        self._phase = "stopping"
        try:
            await asyncio.wait_for(self.lifecycle.shutdown(), self.stop_deadline_s)
        except asyncio.TimeoutError:
            log.error("关停超过期限 %.0f 秒，不再等待：只做最后两步（关账本、释放旧入口的锁），其余交给下次启动的恢复",
                      self.stop_deadline_s)
            await self._last_resort()
        self._phase = "stopped"

    async def _last_resort(self) -> None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.ledger.close(), LAST_RESORT_S)
        with contextlib.suppress(Exception):
            self.legacy.release_all()

    async def _hook_stop_accepting(self) -> None:
        self.stop_accepting()

    async def _hook_ops_stop(self) -> None:
        if self.switch is not None:
            await self.switch.stop()
        if self.close_all is not None and close_all_module._installed is self.close_all:
            close_all_module.install(None)  # 别的（更新的）内核装的不动

    async def _hook_protection_stop(self) -> None:
        if self.takeover is not None:
            await self.takeover.stop()
        if self.m1 is not None:
            await self.m1.stop()
        await self.protection.stop()

    async def _hook_coordinator_stop(self) -> None:
        # 协调者是一次性对象；排空到点还没结束的任务它会自己取消，留给重启恢复
        await self.coordinator.stop(self._drain_seconds())

    async def _hook_quiesce_jobs(self) -> None:
        task = self._kick_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        pending = [t for t in self._inflight if not t.done()]
        if pending:
            await asyncio.wait(pending, timeout=JOB_QUIESCE_S)
        if self.scheduler is not None and self.scheduler.running:
            self.scheduler.shutdown(wait=False)  # 还没收尾的作业在这里被取消

    async def _hook_stream_stop(self) -> None:
        if self.stream is not None:
            await self.stream.stop()

    async def _hook_bus_drain(self) -> None:
        try:
            await self.bus.drain(BUS_DRAIN_S)
        except asyncio.TimeoutError:
            log.warning("关停时总线 %.0f 秒内没有排空，剩下的事件放弃", BUS_DRAIN_S)

    async def _hook_guard_stop(self) -> None:
        await self.guard.stop()

    async def _hook_adapter_close(self) -> None:
        await self.adapter.close()

    async def _hook_listsync_close(self) -> None:
        """名单同步的长连接（作业已停，不会再拉）；替身没有 ``close`` 就不管。"""
        close = getattr(self.listsync, "close", None)
        if close is not None:
            await close()

    async def _hook_http_stop(self) -> None:
        server, task = self._server, self._server_task
        if server is None or task is None or task.done():  # 没起来过，或已经退出了（起不来的原因启动时已经抛出）
            return
        server.should_exit = True
        try:
            await asyncio.wait_for(asyncio.shield(task), HTTP_STOP_TIMEOUT_S)
        except asyncio.TimeoutError:
            log.warning("控制接口 %.0f 秒内没有关干净，强制退出", HTTP_STOP_TIMEOUT_S)
            server.force_exit = True
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        except Exception:
            log.exception("控制接口退出时出错")

    async def _hook_unsubscribe(self) -> None:
        for service in (self.riskgate, self.ingest, self.intents, self.registry):
            await service.stop()
        for subscription in self._reactions:
            subscription.cancel()
        self._reactions = []

    async def _hook_notifier_stop(self) -> None:
        await self.notifier.stop()

    async def _hook_bus_stop(self) -> None:
        await self.bus.stop()

    async def _hook_ledger_close(self) -> None:
        await self.ledger.close()

    async def _hook_legacy_release(self) -> None:
        self.legacy.release_all()


# ---------------------------------------------------------------- 装配


def _read_standin_token(settings: Settings) -> str:
    path = Path(settings.standin_token_path)
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise KernelError(f"读不到替身交易所给内核的访问令牌文件 {path}（{exc.strerror}）："
                          "先启动替身交易所（deploy/dev_start.sh 会先起它）") from None
    if not token:
        raise KernelError(f"替身交易所的访问令牌文件 {path} 是空的")
    return token


def build_kernel(settings: Settings, *, clock: Clock | None = None, transport: Transport | None = None,
                 crash: CrashRegistry | None = None, recovery_factory: Callable[..., Any] | None = None,
                 listsync: Any = "auto", adapter: ExchangeAdapter | None = None) -> Kernel:
    """只构造、不启动。打开账本（迁移前自动在线备份）、写本机令牌，别的什么也不做：不连交易所、不起任务。

    ``listsync`` 缺省 ``"auto"``：生产路径（没有传 ``transport``）造真正的 ``listsync.ListSync``（只拉 ``settings.list_url``），
    传了 ``transport``（测试）就不造，要名单的测试用 ``kernel.set_listsync(替身)``；也可以直接传一个名单同步对象或 ``None``。
    ``transport`` 缺省是连 ``settings.standin_url`` 的 HTTP 传输（令牌读 ``settings.standin_token_path``）；测试传
    ``tests/support/inproc.py`` 的进程内传输。``recovery_factory`` 缺省是 ``core.recovery.Recovery``，启动时才导入。"""
    reason = refusal_reason(settings)
    if reason is not None:
        raise StartRefused(reason)
    if settings.engine_mode:  # 引擎模式另走一套装配（见下面的 _build_engine_kernel）；``adapter`` 只有这条路用（测试注入假的适配层）
        return _build_engine_kernel(settings, clock=clock, crash=crash, listsync=listsync, adapter=adapter)
    clock = clock if clock is not None else SystemClock()
    production = transport is None
    if transport is None:
        transport = HttpTransport(settings.standin_url, token=_read_standin_token(settings))
    ledger = Ledger.open(settings.db_path, backup_dir=settings.backup_dir, clock=clock)
    try:
        return _assemble(settings, clock, transport, crash, recovery_factory, ledger,
                         production=production and listsync == "auto", listsync=listsync)
    except BaseException:
        ledger.close_sync()
        raise


def _assemble(settings: Settings, clock: Clock, transport: Transport, crash: CrashRegistry | None,
              recovery_factory: Callable[..., Any] | None, ledger: Ledger, *, production: bool = False,
              listsync: Any = None) -> Kernel:
    bus = EventBus()
    if crash is None:
        crash = CrashRegistry(live=settings.is_live, process_exit=True)  # 进程级：走到崩溃点 os._exit(137)
    if settings.crashpoint:
        crash.arm(settings.crashpoint)
    notifier = Notifier(ledger, bus, clock, urls=settings.alert_urls)
    heartbeat = Heartbeat(settings.var_dir / "kernel" / "heartbeat.json", clock, pid=os.getpid())
    config = ConfigStore(ledger, bus, clock, settings.environment, deploy_switch=settings.model3_deploy_switch)
    cfg = config.get
    instance = settings.instance_id + ledger.nonce  # 订单编号里的实例号；对账只认本实例的系统编号
    modelstate = ModelStateService(ledger, bus, clock)
    registry = Registry(ledger, bus, clock, config_get=cfg)
    riskgate = RiskGate(ledger, bus, clock, config_get=cfg, notifier=notifier)
    intents = IntentService(ledger, bus, clock, notifier=notifier)

    # 唯一的一张写权限令牌：协调者出示它，适配层在写方法出口拿它比对；别的组件拿不到
    capability = WriteCapability("coordinator")
    adapter = StandinAdapter(transport, capability=capability, bus=bus, clock=clock, config_get=cfg)
    stream = adapter.account_stream()

    orders = OrderService(ledger, bus, clock, adapter, instance=instance)
    ingest = Ingest(ledger, bus, clock, adapter, instance=instance, config_get=cfg)
    limits = Limits(clock, config_get=cfg)
    rules = InstrumentRules(clock)
    server_clock = ServerClock(clock)
    candles = CandleService(adapter, ledger, bus, clock, server_clock, config_get=cfg)
    boxed: dict[str, Any] = {}  # 协调者先于模型 1 造出来：名单复核钩子经这里取到后造的模型 1

    def list_check(symbol: str, side: Any) -> tuple[bool, str]:
        service = boxed.get("m1")
        return (False, "模型 1 还没有装配") if service is None else service.list_check(symbol, side)

    coordinator = Coordinator(
        adapter=adapter, capability=capability, ledger=ledger, bus=bus, clock=clock, config_get=cfg,
        modelstate=modelstate, registry=registry, intents=intents, orders=orders, riskgate=riskgate, limits=limits,
        rules=rules, notifier=notifier, crash=crash, list_check=list_check)
    reconciler = Reconciler(
        adapter=adapter, registry=registry, modelstate=modelstate, coordinator=coordinator, ingest=ingest,
        orders=orders, limits=limits, ledger=ledger, bus=bus, clock=clock, config_get=cfg, notifier=notifier,
        instance=instance)
    protection = Protection(
        coordinator=coordinator, registry=registry, modelstate=modelstate, candles=candles, rules=rules,
        adapter=adapter, ledger=ledger, bus=bus, clock=clock, config_get=cfg, notifier=notifier, crash=crash,
        limits=limits)
    legacy = LegacyMutex(legacy_runtime_dir(settings), enabled=settings.legacy_mutex_enabled)
    guard = Guard(settings=settings, adapter=adapter, modelstate=modelstate, bus=bus, clock=clock, config_get=cfg,
                  notifier=notifier, legacy=legacy, risk_status=riskgate.status)
    models: dict[Model, TradingModel] = {Model.M1: StrategyModel(), Model.M2: TakeoverModel(),
                                         Model.M3: ReservedModel()}
    operations = Operations(ledger, clock, bus)
    config_ops = ConfigOps(operations, config)

    local_token = _api("auth").write_local_token(settings.local_token_path)  # 0600
    context = _api("context").ApiContext(
        settings=settings, clock=clock, ledger=ledger, bus=bus, modelstate=modelstate, registry=registry,
        config=config, riskgate=riskgate, limits=limits, notifier=notifier, models=models, local_token=local_token,
        heartbeat_path=heartbeat.path,
        ops_wiring=OpsWiring(coordinator=coordinator, adapter=adapter, rules=rules, orders=orders))
    app = _api("app").create_app(context)
    app.state.config_ops = config_ops  # 控制接口的 PUT /config 与内核共用一个 ConfigOps（它那把串行锁才起作用）
    app.state.candles = candles  # /candles 在账本不足时用它补数

    kernel = Kernel(
        settings=settings, clock=clock, bus=bus, ledger=ledger, crash=crash, adapter=adapter, stream=stream,
        notifier=notifier, heartbeat=heartbeat, config=config, modelstate=modelstate, registry=registry,
        intents=intents, orders=orders, ingest=ingest, riskgate=riskgate, limits=limits, rules=rules,
        server_clock=server_clock, candles=candles, coordinator=coordinator, reconciler=reconciler,
        protection=protection, legacy=legacy, guard=guard, models=models, operations=operations,
        config_ops=config_ops, app=app, recovery_factory=recovery_factory)
    context.ops_wiring.recover = kernel.rerun_recovery  # 重新恢复要用内核自己的恢复工厂
    context.ops_wiring.last_recovery = lambda: kernel.recovery_result

    # M2 操作服务：全应用一套（锁才起作用），一键全平与切换共用它的 deps
    ops_services = _api("routes_ops").build_ops_services(context, operations=operations)
    app.state.ops_services = ops_services
    kernel.close_all = CloseAll(ops_services.deps, intents=intents, bus=bus, crash=crash)
    kernel.switch = Switch(ops_services.deps, intents=intents, close_all=kernel.close_all, bus=bus, crash=crash)
    app.state.bulk_ops = BulkOps(kernel.close_all, kernel.switch)

    # M3 模型 2：识别与自动接管，以及接管类操作（经保护单管理串行）
    kernel.takeover = TakeoverService(
        registry=registry, modelstate=modelstate, coordinator=coordinator, adapter=adapter, ledger=ledger, bus=bus,
        clock=clock, config_get=cfg, notifier=notifier, crash=crash)
    kernel.takeover_ops = TakeoverOps(ops_services.deps, service=kernel.takeover, protection=protection, ledger=ledger)
    app.state.takeover_ops = kernel.takeover_ops

    # M4 模型 1：名单同步（并行任务实现；还没有就留空，由 set_listsync 接入）与按名单自动交易
    kernel.m1 = StrategyService(
        registry=registry, modelstate=modelstate, coordinator=coordinator, candles=candles, ledger=ledger, bus=bus,
        clock=clock, config_get=cfg, notifier=notifier, rules=rules, limits=limits, listsync_get=lambda: kernel.listsync)
    boxed["m1"] = kernel.m1
    app.state.m1 = kernel.m1
    # 状态条的「选币名单」：每次请求现取名单同步的当前视图（没有接入时是 None）
    context.list_view = lambda: None if kernel.listsync is None else kernel.listsync.current()
    if production:
        listsync = _make_listsync(settings, ledger=ledger, bus=bus, clock=clock, config_get=cfg, rules=rules,
                                  notifier=notifier)
    if listsync is not None and listsync != "auto":
        kernel.set_listsync(listsync)
    return kernel


def _make_listsync(settings: Settings, **parts: Any) -> Any:
    """造名单同步（``dmr_kernel.listsync.ListSync``，只拉 ``settings.list_url``）。模块还没有就返回 None。"""
    try:
        cls = getattr(importlib.import_module("dmr_kernel.listsync"), "ListSync", None)
    except ImportError:
        cls = None
    if cls is None:
        log.warning("名单同步模块还没有提供 ListSync：模型 1 拿不到名单")
        return None
    return cls(url=settings.list_url, **parts)


# ---------------------------------------------------------------- 引擎模式（DMR_ENV=engine）
#
# 交易由 bit/ 多币种引擎做，内核只做三件事：往桥接目录写设置、名单和指令；只读打开引擎的账本给接口用；监视引擎的心跳。
# 内核自己的交易部件（协调者、登记簿、意图、订单、入账、风控闸、上限、对账、保护单管理、旧入口互斥、守护、模型 1、接管）
# 都不装配，``EngineKernel`` 上对应的字段是 None；不构造写权限令牌，适配层只有公共读方法。
# 缺省模式进不到这一节：入口只有 ``refusal_reason`` 和 ``build_kernel`` 里各一处判断。这一节用到的桥接模块、
# 引擎账本读取器、Binance 适配层都在函数体里导入，缺省模式不加载它们。

# 引擎模式的作业名（注册进调度器时也用它做作业号）。list_poll 不在表里：有名单同步时由 _ensure_list_job 另加
ENGINE_JOB_NAMES = ("heartbeat", "seat_expiry", "server_time", "rules_refresh", "bar_close_short", "bar_close_long",
                    "ledger_backup", "ledger_checkpoint", "bridge_write", "engine_watch",
                    "engine_ledger_backup")   # 第二阶段 K-8（WP-15）：引擎账本每小时在线备份
BRIDGE_WRITE_S = 10  # 重写 settings.json、watchlist.json 的间隔（引擎按 60 秒判新鲜）
ENGINE_WATCH_S = 10  # 引擎监视的间隔
__all__ += ["BRIDGE_WRITE_S", "ENGINE_JOB_NAMES", "ENGINE_WATCH_S", "EngineKernel"]

STUB_FRESH_MS = 30_000  # 替身内核写的设置文件在这么久以内算「它还在写」
ENGINE_BAR_KEYS = ("kline_delay_s", "timeframe_short", "timeframe_long")  # 这三项变了要重排两个 K 线作业
_STUB_BOOT_PREFIX = "stub-"
# 写指令的操作（操作类型的取值）→ 指令的种类；其余操作不写指令
_ENGINE_COMMAND_KINDS = {"close_one": "close_one", "partial_close": "partial_close", "close_all": "close_all",
                         "switch": "switch_model"}


@dataclass(eq=False, repr=False)
class EngineKernel(Kernel):
    """引擎模式的内核。启动、关停的骨架沿用 ``Kernel``（生命周期阶段、调度器、控制接口），换掉的是装配内容和启动顺序。"""

    engine: Any = None  # bridge.EngineBridge（门面；和 app.state.engine、OpsDeps.engine 是同一个对象）
    engine_tasks: Any = None  # ops.common.EngineTasks（和 OpsDeps.engine_tasks 是同一个对象）
    writer_lock: Any = None  # bridge.acquire_writer_lock 的返回值，关停最后一步释放

    def __post_init__(self) -> None:
        if not self.jobs:
            self.jobs = {name: getattr(self, f"_job_{name}") for name in ENGINE_JOB_NAMES}
        super().__post_init__()
        self._start_ms: int | None = None  # 本次 start() 开始的时刻（内核时钟）：重启收尾只收早于它开始的操作

    # ================================================================ 启动

    async def start(self, *, serve_http: bool = True, run_jobs: bool = True) -> None:
        """引擎模式的启动顺序。两个参数的含义同 ``Kernel.start``。失败时异常原样抛出，已经起来的部分由调用方 ``stop()`` 收尾。

        要点：桥接文件在取合约清单之前就写第一遍（内核一起来设置就是新的；这时名单还没拉取，写出的是无效，引擎不会新开仓）；
        监视的第一次检查在控制接口之前（受理操作的时候监视已经有了引擎启动编号的基线）；没有重启恢复，只把上次没做完的
        操作收尾。"""
        if self._phase != "built":
            if self._phase in ("stopping", "stopped"):
                raise RuntimeError("内核已经停止，不能重新启动：请重新装配一个内核（build_kernel）")
            raise RuntimeError("内核已经启动过（Kernel 是一次性对象）")
        self._phase = "starting"
        self._start_ms = self.clock.now_ms()  # 只记这一次；第 9 步的收尾拿它分辨「上次留下的」和「这次启动里新受理的」
        # 1 配置与模型状态；引擎模式只认模型一、模型二，不接受带着抑制原因的旧账本
        await self.config.load()
        self._apply_config()
        await self.modelstate.load()
        self._check_model_state()
        # 2 总线与告警
        await self.bus.start()
        await self.notifier.start()
        # 3 名单作业、操作服务（一键全平与切换）
        self._ensure_list_job()
        await self._start_ops()
        # 4 桥接写入：立刻写第一遍 settings.json 和 watchlist.json
        await self.engine.writer.start()
        # 5 调度器（先写一次内核心跳）
        if run_jobs:
            await self._start_scheduler()
        # 6 合约清单（公共接口；取不到只记警告并安排重试）
        await self._refresh_rules_at_start()
        # 7 引擎监视的第一次检查：记下启动编号的基线和链路状态。必须在控制接口之前
        await self.engine.watch.start()
        # 8 控制接口
        if serve_http:
            await self._start_http()
        # 9 上次进程退出时没做完的操作：按回执或按中断收尾
        await self._close_interrupted_operations()
        # 10 其余定时作业；配置里的周期、取数延迟变了就重排 K 线作业
        if run_jobs:
            self._register_engine_jobs()
            self._reactions.append(self.bus.subscribe(ConfigChanged, self._on_engine_config_changed,
                                                      name="scheduler.engine_config"))
        self._phase = "running"
        log.info("内核已启动：环境 %s，控制接口 %s，定时作业 %s", self.settings.environment.value,
                 f"{self.settings.kernel_host}:{self.settings.kernel_port}" if serve_http else "未起",
                 "已注册" if run_jobs else "未注册")

    def _check_model_state(self) -> None:
        """全新的账本是模型一、没有抑制原因。带着抑制原因的是别的环境用过的账本：引擎模式下清除它们的部件都不装配，
        带着任何一个，「启动」永远不被允许。与其留一个永远开不了闸的内核，不如启动时说清楚。"""
        from dmr_kernel.core.modelstate import SUPPRESSION_LABELS

        snap = self.modelstate.current()
        if snap.active_model is Model.M3:
            raise KernelError("引擎模式只支持模型一、模型二；账本里的生效模型是 m3")
        if snap.suppressions:
            names = "、".join(label for item, label in SUPPRESSION_LABELS.items() if item in snap.suppressions)
            raise KernelError(f"账本里留有抑制原因（{names}）：这是别的环境用过的账本。"
                              "引擎模式没有能清除它们的部件，请换一个全新的数据目录")

    def _register_engine_jobs(self) -> None:
        plan = (
            ("seat_expiry", SHORT_TASK_S),
            ("server_time", MINUTE_S),
            ("rules_refresh", HOUR_S),
            ("ledger_backup", HOUR_S),
            ("ledger_checkpoint", HOUR_S),
            ("bridge_write", BRIDGE_WRITE_S),
            ("engine_watch", ENGINE_WATCH_S),
            ("engine_ledger_backup", HOUR_S),          # 第二阶段 K-8
        )
        for name, seconds in plan:
            self._add_interval(name, seconds)
        for name, trigger in self._bar_triggers().items():
            self._add_job(name, trigger)
        if self.listsync is not None:
            self._add_interval("list_poll", int(self.config.get("list_poll_s")))
            first_run = DateTrigger(run_date=datetime.now(UTC) + timedelta(seconds=1), timezone=UTC)
            self.scheduler.add_job(  # 启动后马上拉一次，不用等一个间隔
                self._tracked("list_poll"), first_run, id="list_poll_first", name="list_poll_first", max_instances=1,
                coalesce=True, misfire_grace_time=None, replace_existing=True)

    def _on_engine_config_changed(self, event: ConfigChanged) -> None:
        """K 线作业的触发时刻在注册时按当时的周期算好：周期或取数延迟一变就重排，否则把周期改小之后会漏根。"""
        if event.key not in ENGINE_BAR_KEYS or self.scheduler is None or not self.scheduler.running:
            return
        for name, trigger in self._bar_triggers().items():
            if self.scheduler.get_job(name) is not None:
                self.scheduler.reschedule_job(name, trigger=trigger)
        log.info("K 线作业已按新配置重排：短周期 %s，长周期 %s，延迟 %s 秒", self.config.get("timeframe_short"),
                 self.config.get("timeframe_long"), self.config.get("kline_delay_s"))

    # ================================================================ 监控集合、恢复

    async def monitored_symbols(self) -> list[str]:
        """K 线要取的合约（交易所原始代码，排序）：当前名单成员 + 引擎持仓的币。这是页面会去看的那些币。

        两样各兜一层（P4 §4.5）：名单判定出错只用引擎持仓的币，持仓读不出只用名单成员，两样都失败是空表；
        一根 K 线的落盘不因为其中一样出错而整批失败。"""
        found: set[Any] = set()
        try:
            content, _view = await self.engine.watchlist()
            found |= {item.get("symbol") for item in content.get("members") or ()}
        except Exception:
            log.exception("K 线监控集合：取名单成员出错，这一次只用引擎持仓的币")
        try:
            found |= {record.symbol for record, _row in await self.engine.positions()}
        except Exception:
            log.exception("K 线监控集合：取引擎持仓出错，这一次只用名单成员")
        return sorted(symbol for symbol in found if isinstance(symbol, str) and symbol)

    async def tracked_symbols(self) -> list[str]:
        """引擎模式没有成交补拉：成交由引擎自己记。"""
        return []

    async def rerun_recovery(self) -> Any:
        raise KernelError("引擎模式没有重启恢复")

    # ================================================================ 合约清单（P4 §4.15：刷新成功也记一条）
    #
    # 函数体照基类写，只多「刷新成功记一条 INFO」。不能先调基类、再看清单非空就记：刷新失败而旧清单还在时
    # 基类只记警告，那样会在失败之后紧跟一条「已刷新」。

    async def _refresh_rules_at_start(self) -> None:
        if not await self.rules.refresh(self.adapter):
            log.warning("启动时没有读到合约清单（交易所读不到或清单为空）")
            self._retry_rules_soon()
            return
        log.info("合约清单已刷新：%s 个合约（Binance 公共行情）", len(self.rules.all()))

    async def _job_rules_refresh(self) -> None:
        if not await self.rules.refresh(self.adapter):
            log.warning("合约清单刷新失败，继续使用旧清单" if self.rules.all() else "合约清单刷新失败，目前没有任何清单可用")
            self._retry_rules_soon()
            return
        log.info("合约清单已刷新：%s 个合约（Binance 公共行情）", len(self.rules.all()))

    # ================================================================ 上次没做完的操作

    async def _close_interrupted_operations(self) -> None:
        """上次进程退出时还没到终态的操作：写了指令的按引擎的回执记，没有回执的和不写指令的记为中断
        （没有回执而指令还在等引擎处理的记为结果未知）。

        只收开始时刻早于本次 ``start()`` 开始时刻的操作：控制接口（第 8 步）先于收尾（第 9 步）打开，这中间受理的
        操作不是上次留下的，它的后台任务还在跑。
        引擎模式跳过重启恢复，原来由恢复做的这件事在这里补上。操作锁不用管：模型状态加载时已经全部清掉。
        一个操作记不下来不挡别的操作（它留在进行中，下次启动再收）。"""
        from dmr_kernel.ledger import repo_recovery

        records = await self.ledger.read(repo_recovery.active_operations)
        link: tuple[str, str | None] | None = None
        for record in records:
            if self._start_ms is not None and record.started_ms >= self._start_ms:
                continue  # 本次启动开始之后才登记的操作：不是上次没做完的
            try:
                kind = _ENGINE_COMMAND_KINDS.get(record.op_type.value)
                if kind is not None and link is None:
                    link = await self._engine_link_now()
                await self._close_interrupted(record, kind, link)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("启动收尾：操作 %s 没能记成终态（留在进行中，下次启动再收）", record.op_id)

    async def _engine_link_now(self) -> tuple[str, str | None]:
        try:
            return await self.engine.link()
        except Exception as exc:
            log.exception("启动收尾：读引擎链路状态出错")
            return "missing", f"读链路状态时出错（{type(exc).__name__}）"

    async def _engine_model_now(self) -> str | None:
        """引擎现在的模型（现读）；账本读不到是 None。"""
        snap = await self.engine.snapshot(max_age_ms=0)
        model = snap.state.get("model") if snap.available else None
        return model if isinstance(model, str) and model else None

    async def _pending_command(self, cid: str) -> dict | None:
        """这条指令是不是还在等引擎处理（在指令目录里、没有回执、没过期）。读指令目录出错时按「不是」处理，只记日志。"""
        try:
            return await self.engine.pending_command(command_op_id=cid)
        except Exception:
            log.exception("启动收尾：读指令目录出错，指令 %s 按没有在等引擎处理收尾", cid)
            return None

    async def _close_interrupted(self, record: Any, kind: str | None, link: tuple[str, str | None] | None) -> None:
        from dmr_kernel.bridge import command_op_id
        from dmr_kernel.core.types import OperationStatus
        from dmr_kernel.ops import common as ops_common

        op_id, op_type = record.op_id, record.op_type.value
        if kind is None:  # 启动、停止这类不写指令的操作：没有回执可看
            await self.operations.finish(op_id, OperationStatus.ABORTED, result={
                "interrupted": True, "reason": "内核重启时这个操作还没做完", "op_type": op_type})
            log.warning("启动收尾：操作 %s（%s）在内核重启时还没做完，已记为中断", op_id, op_type)
            return
        is_switch = kind == "switch_model"
        kernel_model = self.modelstate.current().active_model.value
        cid = command_op_id(op_id)
        ack = await self.engine.commands.read_ack(cid)
        pending = await self._pending_command(cid) if ack is None else None
        if pending is not None:
            # 没有回执，但指令还在指令目录里、没过期：引擎可能照常执行。记结果未知（不是中断），
            # 并像运行时等回执超时那样登记，回执晚到时监视发一条 engine_late_ack
            expires = pending["expires_ms"]
            try:  # 外来指令文件的 expires_ms 可能超出日期范围（P4 §4.11）：换算不了给「时间未知」，照常记结果未知
                expires_text = datetime.fromtimestamp(expires / 1000, tz=timezone.utc).strftime(
                    "%Y-%m-%d %H:%M:%S UTC")
            except (OverflowError, OSError, ValueError, TypeError):
                expires_text = "时间未知"
            waiting: dict[str, Any] = {
                "interrupted": True,
                "reason": f"指令还在等引擎处理，最晚 {expires_text} 过期；引擎可能照常执行，请先看持仓再决定是否重发",
                "op_type": op_type, "command_op_id": cid, "expires_ms": expires}
            if is_switch:  # 切换：写上两边各是什么模型
                waiting.update(active_model=kernel_model, engine_model=await self._engine_model_now())
            await self.operations.finish(op_id, OperationStatus.UNKNOWN, result=waiting)
            watch = getattr(self.engine, "watch", None)
            if watch is not None:
                try:
                    watch.note_timeout(op_id, cid)
                except Exception:
                    log.exception("启动收尾：操作 %s 登记等回执超时出错", op_id)
            log.warning("启动收尾：操作 %s（%s）的指令还在等引擎处理（最晚 %s 过期），已记为结果未知", op_id, op_type,
                        expires_text)
            return
        if ack is None:
            result: dict[str, Any] = {
                "interrupted": True, "reason": "内核重启时这个操作还没做完；指令是否已被引擎执行，请看持仓页和引擎的回执",
                "op_type": op_type, "command_op_id": cid}
            if is_switch:  # 切换：写上两边各是什么模型
                result.update(active_model=kernel_model, engine_model=await self._engine_model_now())
            await self.operations.finish(op_id, OperationStatus.ABORTED, result=result)
            self.notifier.raise_alert(
                AlertLevel.WARNING, "operation_interrupted",
                f"操作 {op_id}（{op_type}）在内核重启时还没做完，也没有引擎的回执，已记为中断；"
                "指令是否已被引擎执行，请看持仓页和引擎的回执", dedupe_key=f"operation_interrupted:{op_id}")
            return

        # 有回执：状态的换算和操作进行时用的是同一张表（ops.common 里的那一份，不另抄）
        status, message = ops_common.ack_verdict(ack)
        mode, finished, warnings = ack.get("mode"), ack.get("finished_ms"), ack.get("warnings")
        link_state, link_reason = link if link is not None else ("missing", None)
        common: dict[str, Any] = {
            "engine": True, "command_op_id": cid, "kind": kind,
            "ack_status": ops_common.ack_text(ack.get("status")), "reason": ops_common.ack_text(ack.get("reason")),
            "warnings": [str(item) for item in warnings] if isinstance(warnings, list) else [],
            "mode": mode if mode in ("dry", "live") else None,
            "finished_ms": finished if isinstance(finished, int) and not isinstance(finished, bool) else None,
            "waited_ms": 0,  # 这一次没有等：回执是重启之后直接读到的
            "message": message, "engine_link": link_state, "engine_link_reason": link_reason}
        if not is_switch:
            rows = None
            result = {**common, "recovered_after_restart": True}
            if kind in ("close_one", "partial_close"):  # 和正常路径相同的七个键（P4 §4.17）
                result = {**common, **ops_common.close_keys_from_ack(status, ack), "recovered_after_restart": True}
            if kind == "close_all":  # 没有预览时的持仓可对：每一行的 position_id 都是 None，行靠币种、方向辨认
                rows = await self.engine.per_position_rows(ack, [])
                result = {**common, "per_position": rows, "recovered_after_restart": True}
            await self.operations.finish(op_id, status, result=result, per_position=rows)
            log.info("启动收尾：操作 %s（%s）按引擎的回执记为 %s", op_id, op_type, status.value)
            return

        # 切换模型：提交在 set_active_model。回执是 ok 而内核的生效模型没改，说明内核在两步之间退出了
        gate = self.modelstate.current().gate.value
        if status is OperationStatus.SUCCEEDED:
            engine_model = await self._engine_model_now()
            if engine_model is None:  # 账本读不到：登记切换时写进 scope 的就是目标模型
                engine_model = record.scope if isinstance(record.scope, str) and record.scope else None
            if engine_model == kernel_model:
                result = {"status": "succeeded", "active_model": kernel_model, "engine_model": engine_model,
                          "gate": gate, "detail": "引擎已执行切换，内核的生效模型已是目标模型",
                          "recovered_after_restart": True, "engine": common}
            else:
                status = OperationStatus.PARTIAL
                shown = engine_model or "未知"
                result = {"status": "partial", "active_model": kernel_model, "engine_model": engine_model,
                          "gate": gate,
                          "reason": (f"引擎已切到 {shown}，内核重启时还没来得及改，仍是 {kernel_model}。"
                                     f"请在网页上再切一次到 {shown}"),
                          "recovered_after_restart": True, "engine": common}
                # 不在这里改生效模型：模型只由有口令、有审计的切换操作来改
                self.notifier.raise_alert(
                    AlertLevel.WARNING, "engine_model_mismatch",
                    f"引擎的模型是 {shown}，内核的生效模型是 {kernel_model}：引擎不会新开仓。"
                    f"在网页上切换到 {shown} 即可对齐",
                    dedupe_key=f"engine_model_mismatch:{kernel_model}:{shown}")
        else:
            result = {"status": status.value, "active_model": kernel_model,
                      "engine_model": await self._engine_model_now(), "gate": gate, "reason": message,
                      "recovered_after_restart": True, "engine": common}
        await self.operations.finish(op_id, status, result=result)
        log.info("启动收尾：切换操作 %s 按引擎的回执记为 %s", op_id, status.value)

    # ================================================================ 作业

    async def _job_list_poll(self) -> None:
        """拉取一次名单，紧接着让名单判定看一眼这次的结果。两句之间没有 await，下一次拉取插不进来：
        每一次拉取的结果都被看到，「平台说无效之后再超时一次」不会把已作废的名单判回有效。"""
        await super()._job_list_poll()
        try:
            self.engine.lists.observe()
        except Exception:
            log.exception("名单拉取之后让名单判定看这一次的结果时出错（下一次写入、下一次请求照常会看）")

    async def _job_bridge_write(self) -> None:
        await self.engine.writer.tick()

    async def _job_engine_watch(self) -> None:
        await self.engine.watch.tick()

    async def _job_engine_ledger_backup(self) -> None:
        """第二阶段 K-8（WP-15）：引擎账本每小时在线备份到 ``backup_dir/engine/``（源库只读打开，WAL 下不挡引擎写）。
        读不到指向文件：记一行日志就返回（没有引擎就没有账本），不告警。备份失败告警（WARNING，去重）。"""
        from dmr_kernel.ledger.backup import online_backup
        from dmr_kernel.ledger.engine_reader import EngineLedgerUnavailable, read_pointer

        try:
            pointer = await asyncio.to_thread(read_pointer, self.engine.layout.root)
        except EngineLedgerUnavailable as exc:
            log.info("引擎账本备份：读不到指向文件（%s），这一次不备份", exc.reason)
            return
        source = self.engine.layout.root / pointer.db_file
        dest = self.settings.backup_dir / "engine"
        try:
            target = await asyncio.to_thread(online_backup, source, dest, now_ms=self.clock.now_ms(),
                                             label=f"engine-{pointer.mode}")
        except Exception as exc:
            log.error("引擎账本在线备份失败（%s）：%s", dest, type(exc).__name__)
            self.notifier.raise_alert(AlertLevel.WARNING, "engine_ledger_backup_failed",
                                      f"引擎账本在线备份失败（{dest}）：{type(exc).__name__}",
                                      dedupe_key="engine_ledger_backup_failed")
            return
        log.info("引擎账本已在线备份：%s", target)

    # ================================================================ 关停（碰到未装配部件的钩子，重写成对 None 安全）
    #
    # 关停时不再多写一遍 settings.json：内核停了以后文件自然变旧，引擎 60 秒后停止新开仓。

    async def _hook_ops_stop(self) -> None:
        await super()._hook_ops_stop()
        if self.engine_tasks is not None:  # 还在后台等回执的操作：任务取消，操作留在进行中，下次启动按回执收尾
            await self.engine_tasks.stop()

    async def _hook_protection_stop(self) -> None:
        # 先停监视、后停写入器（P4 §4.1）：监视的检查会让写入器重写，写入器停了以后不能再有检查在跑
        watch = getattr(self.engine, "watch", None)
        if watch is not None:
            await watch.stop()
        await self.engine.writer.stop()

    async def _hook_coordinator_stop(self) -> None:
        return None

    async def _hook_guard_stop(self) -> None:
        return None

    async def _hook_unsubscribe(self) -> None:
        for subscription in self._reactions:
            subscription.cancel()
        self._reactions = []

    async def _hook_legacy_release(self) -> None:
        if self.writer_lock is not None:
            self.writer_lock.release()

    async def _last_resort(self) -> None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.ledger.close(), LAST_RESORT_S)
        with contextlib.suppress(Exception):
            if self.writer_lock is not None:
                self.writer_lock.release()


def _stub_is_writing(settings_path: Path, now_ms: int) -> bool:
    """桥接目录里的 settings.json 是不是替身内核（control_stub）刚写的：启动编号以 ``stub-`` 开头，并且写入时刻距现在
    不到 30 秒。文件不存在、读不了、内容不是这个样子，都不算。"""
    import json

    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    boot_id, written_ms = data.get("kernel_boot_id"), data.get("written_ms")
    if not isinstance(boot_id, str) or not boot_id.startswith(_STUB_BOOT_PREFIX):
        return False
    if isinstance(written_ms, bool) or not isinstance(written_ms, int):
        return False
    return now_ms - written_ms < STUB_FRESH_MS


def _prepare_bridge_dir(layout: Any) -> None:
    """桥接目录不存在就建出来；存在时必须是可读、可写、可进入的目录。``control/`` 和它下面的指令、回执目录已存在就不动。"""
    root = layout.root
    try:
        root.mkdir(parents=True, exist_ok=True)
        if not os.access(root, os.R_OK | os.W_OK | os.X_OK):
            raise KernelError(f"桥接目录不可用：{root}（没有读、写或进入的权限）")
        for path in (layout.control, layout.commands, layout.acks):
            path.mkdir(exist_ok=True)
    except OSError as exc:
        raise KernelError(f"桥接目录不可用：{root}（{type(exc).__name__}：{exc.strerror or exc}）") from None


def _build_engine_kernel(settings: Settings, *, clock: Clock | None, crash: CrashRegistry | None, listsync: Any,
                         adapter: ExchangeAdapter | None) -> EngineKernel:
    """引擎模式的 ``build_kernel``：先查桥接目录、取写入方的独占锁、确认没有替身内核在写，再打开账本、装配。

    只构造、不启动。任何一项检查不过抛 ``KernelError``（已经拿到的写入锁先释放）；打开账本之后出任何异常，
    关账本、释放写入锁、原样抛出（``build_kernel`` 自己的收尾在这个分支之后，管不到这里）。
    ``listsync`` 是 ``"auto"`` 时造真正的名单同步；测试传 ``None`` 或替身对象。"""
    from dmr_kernel.bridge import acquire_writer_lock, bridge_layout

    clock = clock if clock is not None else SystemClock()
    bridge_dir = settings.bridge_dir
    if bridge_dir is None or not Path(bridge_dir).is_absolute():
        raise KernelError("引擎模式需要桥接目录（DMR_BRIDGE_DIR）")
    layout = bridge_layout(bridge_dir)
    _prepare_bridge_dir(layout)
    try:
        writer_lock = acquire_writer_lock(layout)
    except BlockingIOError:
        raise KernelError("另一个内核正在往这个桥接目录写设置") from None
    except OSError as exc:
        raise KernelError(f"桥接目录不可用：{layout.root}（写入锁建不出来，{type(exc).__name__}："
                          f"{exc.strerror or exc}）") from None
    try:
        if _stub_is_writing(layout.settings, clock.now_ms()):
            raise KernelError("替身内核（control_stub）正在往这个桥接目录写设置，先把它停掉")
        # P4 §5.2、§13 M1：替身写入检查通过之后写部署标记；写不成内核不启动（没有标记，命令行就认不出引擎模式）
        from dmr_kernel.bridge import kernel_pointer_path, write_kernel_pointer

        try:
            write_kernel_pointer(layout, settings, os.getpid(), clock.now_ms())
        except Exception as exc:
            raise KernelError(f"部署标记写不进去：{kernel_pointer_path(layout)}（{type(exc).__name__}："
                              f"{getattr(exc, 'strerror', None) or exc}）") from None
        ledger = Ledger.open(settings.db_path, backup_dir=settings.backup_dir, clock=clock)
    except BaseException:
        writer_lock.release()
        raise
    try:
        if adapter is None:  # 公共行情：没有密钥，写方法一律不可用
            from dmr_kernel.exchange.binance import BinanceAdapter

            adapter = BinanceAdapter()
        return _assemble_engine(settings, clock, crash, ledger, adapter=adapter, listsync=listsync,
                                production=listsync == "auto", writer_lock=writer_lock)
    except BaseException:
        ledger.close_sync()
        writer_lock.release()
        raise


def _assemble_engine(settings: Settings, clock: Clock, crash: CrashRegistry | None, ledger: Ledger, *,
                     adapter: ExchangeAdapter, listsync: Any, production: bool, writer_lock: Any) -> EngineKernel:
    from dmr_kernel.bridge import EngineBridge, bridge_layout, new_kernel_boot_id
    from dmr_kernel.bridge import views as engine_views
    from dmr_kernel.bridge.watch import EngineWatch
    from dmr_kernel.bridge.writer import BridgeWriter, CommandChannel, WatchlistSource
    from dmr_kernel.ledger.engine_reader import EngineReader
    from dmr_kernel.ops.close_all import EngineCloseAll
    from dmr_kernel.ops.common import EngineTasks
    from dmr_kernel.ops.switch import EngineSwitch

    bus = EventBus()
    if crash is None:
        crash = CrashRegistry(live=settings.is_live, process_exit=True)
    if settings.crashpoint:
        crash.arm(settings.crashpoint)
    notifier = Notifier(ledger, bus, clock, urls=settings.alert_urls)
    heartbeat = Heartbeat(settings.var_dir / "kernel" / "heartbeat.json", clock, pid=os.getpid())
    config = ConfigStore(ledger, bus, clock, settings.environment, deploy_switch=settings.model3_deploy_switch)
    cfg = config.get
    modelstate = ModelStateService(ledger, bus, clock)
    rules = InstrumentRules(clock)
    server_clock = ServerClock(clock)
    candles = CandleService(adapter, ledger, bus, clock, server_clock, config_get=cfg)
    models = engine_views.engine_models()  # 三个模型的按钮文字；不是内核自己的模型对象
    operations = Operations(ledger, clock, bus)
    config_ops = ConfigOps(operations, config)

    local_token = _api("auth").write_local_token(settings.local_token_path)  # 0600
    context = _api("context").ApiContext(
        settings=settings, clock=clock, ledger=ledger, bus=bus, modelstate=modelstate, registry=None,
        config=config, riskgate=None, limits=None, notifier=notifier, models=models, local_token=local_token,
        heartbeat_path=heartbeat.path,
        ops_wiring=OpsWiring(coordinator=None, adapter=adapter, rules=rules, orders=None))
    app = _api("app").create_app(context)
    app.state.config_ops = config_ops
    app.state.candles = candles  # /candles 在账本不足时用它补数（公共行情）

    # 桥接：名单判定全进程只有一个出口，写入器和门面拿的是同一个对象（文件、名单页、状态条因此是同一个结论）
    layout = bridge_layout(settings.bridge_dir)
    kernel_boot_id = new_kernel_boot_id()
    lists = WatchlistSource(list_view=lambda: context.list_view(), rules=rules, clock=clock)  # 晚绑定：下面才赋值
    writer = BridgeWriter(layout=layout, clock=clock, bus=bus, ledger=ledger, notifier=notifier,
                          modelstate=modelstate, config_get=cfg, watchlist=lists, kernel_boot_id=kernel_boot_id)
    engine = EngineBridge(layout=layout, clock=clock, reader=EngineReader(layout.root, now_ms=clock.now_ms),
                          writer=writer, commands=CommandChannel(layout=layout, clock=clock), config_get=cfg,
                          lists=lists, kernel_boot_id=kernel_boot_id)
    watch = EngineWatch(engine=engine, clock=clock, bus=bus, notifier=notifier, modelstate=modelstate,
                        config_get=cfg, rules=rules,   # 第二阶段 K-6：交易层告警的阈值、合约清单、告警水位文件
                        marks_file=settings.var_dir / "kernel" / "engine-watch-marks.json")
    engine.watch = watch
    if getattr(settings, "engine_rescue_unit", None) is not None:  # X1 §3.11：通道开关设了才造；只有这里传真的启动命令
        from dmr_kernel.bridge import rescue
        engine.rescue = rescue.RescueChannel(root=layout.root, clock=clock, unit=settings.engine_rescue_unit,
                                             snapshot=engine.snapshot, ledger=ledger, notifier=notifier,
                                             run=rescue.real_systemctl_run,
                                             scope=getattr(settings, "engine_rescue_scope", "user"))
    engine.writer.boot_guard = watch.boot_changed  # 写之前比一次引擎的启动编号：变了就先按已停止写出
    app.state.engine = engine  # 只读接口据此走引擎分支

    kernel = EngineKernel(
        settings=settings, clock=clock, bus=bus, ledger=ledger, crash=crash, adapter=adapter, stream=None,
        notifier=notifier, heartbeat=heartbeat, config=config, modelstate=modelstate, registry=None,
        intents=None, orders=None, ingest=None, riskgate=None, limits=None, rules=rules,
        server_clock=server_clock, candles=candles, coordinator=None, reconciler=None,
        protection=None, legacy=None, guard=None, models=models, operations=operations,
        config_ops=config_ops, app=app, engine=engine, engine_tasks=EngineTasks(), writer_lock=writer_lock)

    # 操作服务：全应用一套；引擎和后台等回执的任务表事后填进它的 deps（启动、停止、平仓都经这两样走引擎分支）
    ops_services = _api("routes_ops").build_ops_services(context, operations=operations)
    ops_services.deps.engine = engine
    ops_services.deps.engine_tasks = kernel.engine_tasks
    app.state.ops_services = ops_services
    kernel.close_all = EngineCloseAll(ops_services.deps, bus=bus)
    kernel.switch = EngineSwitch(ops_services.deps, close_all=kernel.close_all, bus=bus)
    app.state.bulk_ops = BulkOps(kernel.close_all, kernel.switch)
    # 不设 app.state.m1、app.state.takeover_ops：五个逐仓接管接口自己答 501

    # 名单同步原样复用；状态条和名单文件都经上面的 lists 取它的当前视图（没有接入时是 None）
    context.list_view = lambda: None if kernel.listsync is None else kernel.listsync.current()
    if production:
        listsync = _make_listsync(settings, ledger=ledger, bus=bus, clock=clock, config_get=cfg, rules=rules,
                                  notifier=notifier)
    if listsync is not None and listsync != "auto":
        kernel.set_listsync(listsync)
    log.info("引擎模式：内核不装配自己的交易部件（协调者、登记簿、风控闸、对账、保护单管理、守护、模型 1、接管都没有），"
             "不持有写权限令牌；桥接目录 %s，内核启动编号 %s", layout.root, kernel_boot_id)
    return kernel


# ---------------------------------------------------------------- 生产入口


def _complain(message: str) -> None:
    log.error("%s", message)
    print(f"内核没有启动：{message}", file=sys.stderr)


async def run_kernel(settings: Settings) -> int:
    """生产入口（``__main__`` 调用）：检查环境 → 取内核锁 → 装配 → 启动 → 等终止信号 → 关停 → 释放锁。

    退出码：0 正常关停；1 装配、启动或关停失败（含另一个内核正在运行）；2 按设计拒绝启动（非替身环境）。"""
    reason = refusal_reason(settings)
    if reason is not None:
        _complain(reason)
        return 2
    try:
        lock = acquire_kernel_lock(settings.kernel_lock_path)
    except KernelLockError as exc:
        _complain(str(exc))
        return 1
    try:
        try:
            kernel = build_kernel(settings)
        except StartRefused as exc:
            _complain(str(exc))
            return 2
        except KernelError as exc:
            _complain(str(exc))
            return 1
        except Exception:
            log.exception("内核装配失败")
            print("内核没有启动：装配失败，详见日志", file=sys.stderr)
            return 1
        return await _serve(kernel)
    finally:
        lock.release()


async def _serve(kernel: Kernel) -> int:
    lifecycle = kernel.lifecycle
    lifecycle.install_signal_handlers()
    start_task = asyncio.ensure_future(kernel.start(serve_http=True, run_jobs=True))
    stop_wanted = asyncio.ensure_future(lifecycle.wait_stop())
    code = 0
    try:
        await asyncio.wait({start_task, stop_wanted}, return_when=asyncio.FIRST_COMPLETED)
        if start_task.done():
            failure = None if start_task.cancelled() else start_task.exception()
            if failure is not None:
                log.error("内核启动失败", exc_info=failure)
                print(f"内核没有启动：{type(failure).__name__}: {failure}", file=sys.stderr)
                code = 1
            else:
                await stop_wanted  # 等终止信号
                log.info("收到终止信号（%s），开始关停", lifecycle.stop_reason or "未说明")
        else:
            # 恢复可能要几十秒，而守护只给 30 秒：启动中收到终止信号就放弃启动，直接按顺序关停
            log.warning("启动中收到终止信号（%s），放弃启动，直接关停", lifecycle.stop_reason or "未说明")
            start_task.cancel()
            await asyncio.gather(start_task, return_exceptions=True)
    finally:
        stop_wanted.cancel()
        await asyncio.gather(stop_wanted, return_exceptions=True)
        try:
            await kernel.stop()
        except Exception:
            log.exception("关停出错")
            code = 1
    return code

"""引擎监视（第 4 层 bridge；引擎模式专用）：失联告警、引擎重启后关闸、账本有新内容时发事件帧。

作业 ``engine_watch`` 每 10 秒调一次 ``tick()``。一次检查分成几步，每一步各自兜住异常：出错记一条日志、接着做下一步；
处理账本的每一行也各自兜一层，单行失败只跳过这一行，基线照常前进。绝不出现「某一行有空字段 → 抛异常 → 基线不动 →
下次还是这一行 → 永远卡住」。检查之间用一把锁串行（定时的那一次和写入器触发的那一次可能撞上）。

1. 启动编号：每次先单独读一次指向文件 ``engine_current.json``（不依赖账本读不读得到，引擎一重启就能看到）。
   和记下的基线不同 → 开仓闸是运行中就置回已停止 → 把基线改成新的编号 → 让写入器立即重写 → 告警。
   先改基线、后重写：否则写入器的 ``boot_guard``（就是这里的 ``boot_changed``）还会判为不同。
   之后要重新按「启动」。引擎那一侧在读到一份新鲜的 ``stopped`` 之前不解锁，两边合起来保证引擎重启后不会凭旧的
   ``running`` 开仓。
2. 链路：``ok`` / ``lost`` / ``missing``（``views.link_of``）。只在变化的那一次告警、发 ``StreamStatusChanged``。
   失联时不改开仓闸：引擎不在就没有人开仓；引擎回来时启动编号必然变了，走第 1 步。
3. 其它告警：引擎的模型和内核的生效模型不一致；闸是运行中而引擎自检有没过的项；闸是运行中而引擎没有解锁
   （兜底：把闸置回已停止，否则内核一直显示「运行中」而引擎永远不解锁）；超时的指令后来有了回执。
4. 事件帧：拿这次的快照和上一次的比，发现有的事件类型（``ReconcileCompleted``、``OrderStateChanged``、
   ``PositionChanged``、``PositionClosed``）。这些事件在引擎模式下只用来让页面刷新，页面上的内容一律来自只读接口。
   第一次读到账本的那次检查只记基线；账本读不到的那次检查不比较、不改基线。

第一次检查（``start()``）只记启动编号的基线和链路状态，不发事件；告警也不当场发：内核启动时闸本来就是已停止。
第一次判定不是 ``ok`` 时记下这一刻，之后状态一直没变、仍不是 ``ok``，满启动宽限（``ENGINE_START_GRACE_MS``，2 分钟）补发一次
这种状态本来该发的告警（``lost`` → ``engine_lost``，``missing`` → ``engine_ledger_unavailable``），不发 ``StreamStatusChanged``；
宽限内状态变了就照「状态变化」告警（P4 §4.4）。先起内核、后起引擎是规定的顺序，所以不能第一次看到 ``lost`` 就告警。

关停时先调 ``stop()``（P4 §4.1）：取消排队中的那一次检查、等正在做的检查做完；之后 ``tick()`` 直接返回，
``boot_changed()`` 照常比较但不再排检查。

5. 交易层告警（第二阶段约定 K-6，WP-13）：在「账本的新内容」之后一步 ``_check_trading``。拦截事件、下单记录按自己的告警水位
   （与发帧水位互不影响）增量读到底，按约定的表告警；状态类条件每次检查都看。要点：
   - 告警水位连同账本身份 ``(模式, 文件名)`` 一起记，持久化到 ``marks_file``（写前先等已入队的告警落账，0600）；
     内核重启后从文件接着读；账本换了文件（演练 → 真实、恢复了旧备份）从这次引擎启动前 1 分钟起补处理。
   - 读事件一律带 ``expect=(模式, 文件名, 启动编号)``：快照之后引擎恰好换了账本，这一次整段不处理、水位不动。
   - 去重由自己的去重表保证（按 UTC 日 / 小时 / 本内核进程只发一次；由事件驱动、键里不带 UTC 日 / 小时的行按
     「约定键#事件编号」，§10 R-13），``Notifier`` 的 300 秒去重只是第二道，键前加账本模式（§10 R-14）。
   - 演练账本的告警 CRITICAL 一律降为 WARNING、文字前加「演练：」；补发的旧事件文字末尾写事件时间。
   缺省模式不装配监视，这一步不存在。
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dmr_kernel.alerts.notifier import Notifier
from dmr_kernel.bridge import ENGINE_LOST_MS, EngineBridge, to_raw_symbol, views
from dmr_kernel.core.clock import Clock
from dmr_kernel.core.events import (
    EventBus,
    OrderStateChanged,
    PositionChanged,
    PositionClosed,
    ReconcileCompleted,
    StreamStatusChanged,
)
from dmr_kernel.core.modelstate import ModelStateService
from dmr_kernel.core.types import AlertLevel, Gate, OpLock, PositionSide
from dmr_kernel.ledger.engine_reader import EngineLedgerUnavailable, EngineSnapshot, read_pointer
from dmr_kernel.bridge.writer import _read_json, atomic_write_json  # 第二阶段 K-6：告警水位文件；单列一行
from dmr_kernel.core.clock import interval_ms  # 第二阶段 K-6：周期的毫秒数；单列一行
from dmr_kernel.core.configdefs import TIMEFRAMES  # 第二阶段 K-6；单列一行

log = logging.getLogger(__name__)

__all__ = ["ENGINE_LOST_MS", "MAX_ORDER_FRAMES", "EngineWatch"]

ENGINE_START_GRACE_MS = 120_000  # 内核启动时引擎已经不在：第一次判定之后满这么久仍不是 ok 才补发告警（P4 §4.4）

MAX_ORDER_FRAMES = 50            # 一次检查最多为多少条新的下单记录发帧
ORDER_QUERY_LIMIT = 500          # 一次检查最多取多少条新的下单记录
TIMEOUT_KEEP = 100               # 等回执超时的条目最多留多少条
TIMEOUT_KEEP_MS = 3_600_000      # 留多久

_STREAM_STATES = {"ok": "connected", "lost": "interrupted", "missing": "stopped"}
_MARK_KEYS = ("finished_cycle_id", "account_snapshot_id", "order_event_id")

# ---- 第二阶段 K-6（WP-13）交易层告警
ALERT_PAGE = 500                 # 一页读多少条
ALERT_MAX_PAGES = 20             # 一次检查最多读多少页；没读完的留到下一次
BACKFILL_LEAD_MS = 60_000        # 换账本时从引擎启动前多久起补处理
STALE_EVENT_MS = 300_000         # 事件时间早于检查时刻这么久以上：文字末尾写「补发」
MARKS_SETTLE_TIMEOUT_S = 5.0     # 写水位文件之前等已入队的告警落账的上限
MARKS_LOG_EVERY_MS = 3_600_000   # 水位文件写失败的日志每小时最多一行
_ONCE_TTL_MS = 7 * 86_400_000    # 「本内核进程内只发一次」的键在去重表里留多久（只为不让表无限增长）
_PERIOD_MIN_TTL_MS = 3_600_000   # 按日 / 小时的键最少留多久（补发的旧事件同一天的几条也只发一次）
TRADING_DEFAULTS = {             # §2.7 的缺省值：config_get 为空或取不到时用
    "engine_alert_list_empty_min": 180, "engine_alert_rules_stale_h": 3, "engine_alert_cycle_overdue_min": 2,
    "engine_alert_consecutive_cycles": 2, "engine_alert_backfill_cycles": 4,
}
_CYCLE_PROBLEMS = ("account_unreachable", "rate_limited", "cycle_error")
_READ_WHAT = {"open_orders_read_failed": "挂单/条件单", "account_config_read_failed": "账户设置",
              "funding_read_failed": "资金费流水", "markets_refresh_failed": "市场信息"}
_SIDE_TEXT = {"long": "多头", "short": "空头", "LONG": "多头", "SHORT": "空头"}
_TOKEN_RE = re.compile(r"([A-Za-z_]+)=(\S*)")
_CODE_RE = re.compile(r'"code"\s*:\s*(-?\d+)')
_SECRET_RE = re.compile(r"((?:listen_?key|signature|api_?key|secret)=)[^&\s'\"]+", re.IGNORECASE)
# K 层修复第 1 轮（K-S-7，§10 R-16）：与引擎 bit/multi/redact.py 的 _APIKEY_HEADER 同一条规则（API Key 请求头写法）
_APIKEY_HEADER_RE = re.compile(r"(X-MBX-APIKEY['\"]?\s*[:=]\s*['\"]?)[A-Za-z0-9]+", re.IGNORECASE)


def _utc_text(ms: int | None) -> str:
    if ms is None:
        return "时间未知"
    try:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (OverflowError, OSError, ValueError):
        return "时间未知"


def _as_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _utc_minute(ms: int | None) -> str:
    if ms is None:
        return "时间未知"
    try:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return "时间未知"


def _utc_day(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def _utc_hour(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H")


def _period_end(ms: int, period: str) -> int:
    """``ms`` 所在 UTC 日（``day``）或 UTC 小时（``hour``）结束的时刻。"""
    size = 86_400_000 if period == "day" else 3_600_000
    return (ms // size + 1) * size


def _tokens(detail: Any) -> dict[str, str]:
    """事件明细里的 ``键=值`` 片段（值到下一个空白为止）。"""
    return dict(_TOKEN_RE.findall(detail)) if isinstance(detail, str) else {}


def _unique_part(value: Any) -> bool:
    """约定去重键里的一个唯一成分（单号、cid、轮次、启动编号）取到了真实的值：不是 None、空串或占位的「-」
    （§10 R-18 ②：``cid`` 为 ``-`` 的仍按没有唯一成分处理；其他成分取不到、键里写成 ``-`` 时同理）。"""
    return value is not None and str(value) not in ("", "-")


def _redact(text: Any) -> str:
    if not isinstance(text, str):
        return ""
    return _APIKEY_HEADER_RE.sub(r"\1***", _SECRET_RE.sub(r"\1***", text))


class EngineWatch:
    def __init__(self, *, engine: EngineBridge, clock: Clock, bus: EventBus, notifier: Notifier,
                 modelstate: ModelStateService, config_get: Callable[[str], Any] | None = None, rules: Any = None,
                 marks_file: Path | None = None) -> None:
        self._engine = engine
        self._clock = clock
        self._bus = bus
        self._notifier = notifier
        self._modelstate = modelstate
        self._lock = asyncio.Lock()                  # 检查之间串行
        self._scheduled: asyncio.Task | None = None  # boot_changed 安排的那一次检查
        self._known_boot_id: str | None = None       # 启动编号的基线；还没读到过是 None
        self._link = "missing"                       # 最近一次检查得到的链路状态
        self._reason: str | None = None
        self._link_seen = False                      # 做过至少一次链路判定（第一次只记，不告警）
        self._marks: dict[str, int | None] | None = None      # 上一次读到账本时的变化标记；None = 还没有基线
        # 上一次的持仓：编号 → (币种, 方向, 版本, 更新时间)
        self._positions: dict[int, tuple[str, PositionSide, int, int | None]] = {}
        self._timeouts: OrderedDict[str, tuple[str, int]] = OrderedDict()   # 操作号 → (指令里的操作号, 登记的时刻)
        self._stopped = False                        # stop() 之后为真：tick 直接返回，boot_changed 不再排检查
        self._first_bad_ms: int | None = None        # 第一次判定不是 ok 的时刻；补发过、或状态变了就清掉
        # ---- 第二阶段 K-6：交易层告警
        self._config_get = config_get                # 告警阈值；为空时用 TRADING_DEFAULTS
        self._rules = rules                          # 合约清单（InstrumentRules）；为空时不做清单相关的两项
        self._marks_file = None if marks_file is None else Path(marks_file)   # 为空时不持久化
        self._alert_marks: dict[str, int] | None = None   # {"gate_event_id", "order_event_id"}；None = 还没读到过账本
        self._alert_ident: tuple[str, str] | None = None  # 告警水位所属的账本 (模式, 文件名)
        self._saved_marks: tuple | None = None       # 上一次写进水位文件的内容（只在变了时再写）
        self._marks_log_ms: int | None = None
        self._sent_keys: dict[str, int] = {}         # 自有去重表：去重键 → 失效时刻
        self._guard_errors: dict[int, set[str]] = {}  # 最近两个轮次号各自出 guard_error 的币
        self._holds_present_done = False             # 「内核启动时暂停表不空」只发一次（暂停表可采信时才算做过，K-S-5）
        self._stop_summary_pending = False           # 「启动时已有的止损缺失」还没做（等它可采信，K-S-5；换账本时作废）
        self._alert_mode: str | None = None          # 这一次检查的账本模式：传给 Notifier 的去重键加它做前缀（§10 R-14）
        self._trade_state: dict[str, Any] = {}       # 状态类条件的计数与基线（换账本时清空）

    # ------------------------------------------------------------ 对外

    async def start(self) -> None:
        """做第一次检查：只记基线和链路状态，不发持仓、订单帧。必须在控制接口开始受理操作之前调。"""
        await self.tick()

    async def tick(self) -> None:
        """作业 ``engine_watch`` 每 10 秒调一次。绝不抛异常；各步互不拖累。``stop()`` 之后直接返回。"""
        if self._stopped:
            return
        try:
            async with self._lock:
                if self._stopped:                    # 排在锁后面等的那一次：停了就不做
                    return
                await self._check()
        except Exception:
            log.exception("引擎监视：这一次检查出错")

    def note_timeout(self, op_id: str, command_op_id: str) -> None:
        """等回执超时的操作在这里登记；之后回执到了，监视发一条 ``engine_late_ack``。最多留 100 条、1 小时。"""
        self._timeouts.pop(op_id, None)
        self._timeouts[op_id] = (command_op_id, self._clock.now_ms())
        while len(self._timeouts) > TIMEOUT_KEEP:
            self._timeouts.popitem(last=False)

    def note_boot(self, boot_id: str) -> None:
        """「启动」自检全过之后、开闸之前调：把基线设成自检时看到的启动编号。

        同步函数，只改基线：不读文件、不动闸、不发告警。意思是「操作员刚刚对着这个引擎进程确认过自检，以它为准」；
        之后引擎再重启，编号和这个基线不同，监视照常关闸。"""
        self._known_boot_id = str(boot_id)

    async def boot_changed(self) -> bool:
        """写入器每次写之前调（``BridgeWriter.boot_guard``）：指向文件里的启动编号和基线不同返回真。

        读不到指向文件、基线是 None、和基线相同 → 假。不同 → 立即安排一次检查（已经有一次在排队就不重复安排）并返回真；
        写入器据此把这一次的开仓闸强制写成 ``stopped``。它自己不动闸、不改基线，这两件事只由 ``tick()`` 做。

        「读不到」只指指向文件不存在或内容不对（``EngineLedgerUnavailable``）。别的错误不在这里吞掉：查不了启动编号时
        不能说「没变」，异常交给写入器，它按「变了」处理（这一次写 ``stopped`` 并告警）。"""
        try:
            pointer = await asyncio.to_thread(read_pointer, self._engine.layout.root)
        except EngineLedgerUnavailable:
            return False
        baseline = self._known_boot_id
        if baseline is None or pointer.boot_id == baseline:
            return False
        if not self._stopped and (self._scheduled is None or self._scheduled.done()):
            self._scheduled = asyncio.ensure_future(self.tick())
        return True

    async def stop(self) -> None:
        """关停时调（在写入器停止之前）：从此 ``tick()`` 直接返回、``boot_changed()`` 不再排检查；排着的那一次检查还没做完
        就取消并等它结束；再等正在做的检查做完（检查锁空出来）。可以重复调用。"""
        self._stopped = True
        pending = self._scheduled
        if pending is not None and not pending.done():
            pending.cancel()
            try:
                await pending
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("引擎监视：停止时取消排队中的检查出错")
        async with self._lock:
            pass

    @property
    def known_boot_id(self) -> str | None:
        """现在的基线；还没读到过是 None。"""
        return self._known_boot_id

    @property
    def link(self) -> str:
        """最近一次检查得到的 ``ok`` / ``lost`` / ``missing``（还没检查过是 ``missing``）。"""
        return self._link

    @property
    def reason(self) -> str | None:
        return self._reason

    # ------------------------------------------------------------ 一次检查

    async def _check(self) -> None:
        now = self._clock.now_ms()
        await self._step("启动编号", self._check_boot())
        snap: EngineSnapshot | None = None
        try:
            snap = await self._engine.snapshot(max_age_ms=0)
        except Exception:
            log.exception("引擎监视：读引擎账本快照时出错")
        if snap is not None:
            await self._step("链路状态", self._call(self._check_link, snap, now))
            await self._step("模型是否一致", self._check_model(snap, now))
            await self._step("引擎自检", self._check_selfcheck(snap))
            await self._step("引擎是否解锁", self._check_armed(snap, now))
            await self._step("账本的新内容", self._check_frames(snap, now))
            await self._step("交易层告警", self._check_trading(snap, now))
        await self._step("晚到的回执", self._check_late_acks(now))

    async def _step(self, name: str, work: Any) -> None:
        try:
            await work
        except Exception:
            log.exception("引擎监视：「%s」这一步出错，接着做下一步", name)

    @staticmethod
    async def _call(func: Any, *args: Any) -> None:
        func(*args)

    # ------------------------------------------------------------ 启动编号

    async def _check_boot(self) -> None:
        try:
            pointer = await asyncio.to_thread(read_pointer, self._engine.layout.root)
        except EngineLedgerUnavailable:
            return                                   # 指向文件读不到：不动闸，基线保留
        new = pointer.boot_id
        old = self._known_boot_id                    # 读完文件之后才取基线：note_boot 可能就在这中间被调
        if old is None:
            self._known_boot_id = new                # 第一次读到：记为基线，不动闸
            return
        if new == old:
            return
        was_running = self._modelstate.current().gate is Gate.RUNNING
        if was_running:
            await self._modelstate.set_gate(
                Gate.STOPPED, reason=f"引擎重启（启动编号 {old[:8]} → {new[:8]}），开仓闸置回已停止")
        self._known_boot_id = new                    # 先改基线，再重写
        await self._engine.writer.write_now()
        if was_running:
            self._notifier.raise_alert(AlertLevel.WARNING, "engine_restarted",
                                       "引擎重启了，开仓闸已置回已停止，需要重新按启动",
                                       dedupe_key=f"engine_restarted:{new}")
        else:
            self._notifier.raise_alert(AlertLevel.INFO, "engine_restarted", "引擎已启动",
                                       dedupe_key=f"engine_restarted:{new}")

    # ------------------------------------------------------------ 链路

    def _check_link(self, snap: EngineSnapshot, now: int) -> None:
        link, reason = views.link_of(snap, now)
        previous, seen = self._link, self._link_seen
        self._link, self._reason, self._link_seen = link, reason, True
        if not seen:                                 # 第一次判定：只记；不是 ok 就记下这一刻，满宽限再补发（P4 §4.4）
            self._first_bad_ms = None if link == "ok" else now
            return
        if link == previous:
            first_bad = self._first_bad_ms
            if first_bad is not None and link != "ok" and now - first_bad >= ENGINE_START_GRACE_MS:
                self._first_bad_ms = None            # 只补发这一次；状态没变，不发 StreamStatusChanged
                self._raise_link_alert(link, reason, snap, now)
            return
        self._first_bad_ms = None                    # 状态变了：走现有的「状态变化」分支
        self._raise_link_alert(link, reason, snap, now)
        self._bus.publish(StreamStatusChanged(state=_STREAM_STATES[link], reason=reason or "", at_ms=now))

    def _raise_link_alert(self, link: str, reason: str | None, snap: EngineSnapshot, now: int) -> None:
        """链路是 ``link`` 时该发的那一条告警（状态变化时、启动宽限满时补发，文字、级别、去重键都相同）。"""
        if link == "lost":
            boot_id = snap.pointer.boot_id if snap.pointer is not None else self._known_boot_id
            heartbeat = views.engine_note(snap, now)["as_of_ms"]
            self._notifier.raise_alert(
                AlertLevel.CRITICAL, "engine_lost",
                f"{reason}（最后一次 {_utc_text(heartbeat)}）。引擎可能已经停止：不会再新开仓；"
                "已有持仓只剩交易所上已挂出的止损单在保护",
                dedupe_key=f"engine_lost:{boot_id}")
        elif link == "missing":
            self._notifier.raise_alert(AlertLevel.WARNING, "engine_ledger_unavailable",
                                       f"读不到引擎账本（{reason}）：持仓、订单、逐笔暂时显示不出来",
                                       dedupe_key=f"engine_ledger_unavailable:{reason}")
        else:
            boot_id = snap.pointer.boot_id if snap.pointer is not None else None
            self._notifier.raise_alert(
                AlertLevel.INFO, "engine_connected",
                f"引擎已连接：模式 {snap.state.get('mode')}，程序 {snap.state.get('program')}，启动编号 {boot_id}")

    # ------------------------------------------------------------ 其它告警

    async def _check_model(self, snap: EngineSnapshot, now: int) -> None:
        if views.link_of(snap, now)[0] != "ok":
            return
        state = self._modelstate.current()
        if OpLock.SWITCHING in state.op_locks:       # 切换正在进行
            return
        engine_model, kernel_model = snap.state.get("model"), state.active_model.value
        if not isinstance(engine_model, str) or not engine_model or engine_model == kernel_model:
            return
        self._notifier.raise_alert(
            AlertLevel.WARNING, "engine_model_mismatch",
            f"引擎的模型是 {engine_model}，内核的生效模型是 {kernel_model}：引擎不会新开仓。"
            f"在网页上切换到 {engine_model} 即可对齐",
            dedupe_key=f"engine_model_mismatch:{kernel_model}:{engine_model}")

    async def _check_selfcheck(self, snap: EngineSnapshot) -> None:
        if not snap.available or self._modelstate.current().gate is not Gate.RUNNING:
            return
        failed = sorted(name for name, item in (views._selfcheck(snap) or {}).items() if not item["ok"])
        if not failed:
            return
        self._notifier.raise_alert(AlertLevel.WARNING, "engine_selfcheck_failed",
                                   f"开仓闸是运行中，但引擎自检有没过的项：{'、'.join(failed)}。引擎不会新开仓",
                                   dedupe_key=f"engine_selfcheck_failed:{','.join(failed)}")

    async def _check_armed(self, snap: EngineSnapshot, now: int) -> None:
        """兜底：闸是运行中而引擎没有解锁。不该出现（启动自检会拦，引擎重启会关闸）。"""
        if views.link_of(snap, now)[0] != "ok" or self._modelstate.current().gate is not Gate.RUNNING:
            return
        if snap.state.get("gate_armed") == "1":
            return
        await self._modelstate.set_gate(Gate.STOPPED, reason="引擎没有解锁（gate_armed 不是 1），开仓闸置回已停止")
        self._notifier.raise_alert(
            AlertLevel.WARNING, "engine_not_armed",
            "开仓闸是运行中，但引擎还没有解锁，不会开仓。开仓闸已置回已停止，等引擎解锁后重新按启动")

    async def _check_late_acks(self, now: int) -> None:
        for op_id, (_command_op_id, noted_ms) in list(self._timeouts.items()):
            if now - noted_ms > TIMEOUT_KEEP_MS:
                self._timeouts.pop(op_id, None)
        for op_id, (command_op_id, _noted_ms) in list(self._timeouts.items()):
            try:
                ack = await self._engine.commands.read_ack(command_op_id)
                if ack is None:
                    continue
                self._timeouts.pop(op_id, None)
                self._notifier.raise_alert(
                    AlertLevel.INFO, "engine_late_ack",
                    f"操作 {op_id} 等回执超时之后，引擎的回执到了：状态 {ack.get('status')}，原因 {ack.get('reason')}。"
                    "操作记录不再改动，持仓和订单以引擎账本为准",
                    dedupe_key=f"engine_late_ack:{op_id}")
            except Exception:
                log.exception("引擎监视：看操作 %s 的回执时出错", op_id)

    # ------------------------------------------------------------ 账本有新内容时发事件帧

    async def _check_frames(self, snap: EngineSnapshot, now: int) -> None:
        if not snap.available:
            return                                   # 账本读不到：不比较、不改基线
        marks = {key: _as_int(snap.marks.get(key)) for key in _MARK_KEYS}
        positions = self._position_map(snap)
        if self._marks is None:                      # 第一次读到账本：只记基线
            self._marks, self._positions = marks, positions
            return
        previous, self._marks = self._marks, dict(marks)
        self._marks["order_event_id"] = previous["order_event_id"]      # 这一项由下单记录那一步自己前进
        await self._step("新的一轮", self._call(self._frames_cycle, snap, previous, marks, now))
        await self._step("新的下单记录", self._frames_orders(previous, marks, now))
        await self._step("持仓的变化", self._call(self._frames_positions, positions, now))

    @staticmethod
    def _grew(previous: dict[str, int | None], marks: dict[str, int | None], key: str) -> bool:
        return marks[key] is not None and (previous[key] is None or marks[key] > previous[key])

    def _frames_cycle(self, snap: EngineSnapshot, previous: dict, marks: dict, now: int) -> None:
        new_account = self._grew(previous, marks, "account_snapshot_id")
        if not new_account and not self._grew(previous, marks, "finished_cycle_id"):
            return
        status, at_ms = "ok", now                    # 这一轮没写账户快照、或快照的时间是空
        if new_account and snap.account is not None:
            ts_ms = _as_int(snap.account.get("ts_ms"))
            if ts_ms is not None:
                status, at_ms = views.reconcile_status(snap) or "ok", ts_ms
        self._bus.publish(ReconcileCompleted(kind="positions", status=status, at_ms=at_ms))

    async def _frames_orders(self, previous: dict, marks: dict, now: int) -> None:
        upto, base = marks["order_event_id"], previous["order_event_id"] or 0
        try:
            if upto is None or upto <= base:
                return
            rows = await self._engine.read("order_events_after", base, upto_id=upto, limit=ORDER_QUERY_LIMIT)
            skipped = False
            for row in rows[-MAX_ORDER_FRAMES:]:
                try:
                    if not self._order_frame(row, now):
                        skipped = True
                except Exception:
                    log.exception("引擎监视：处理下单记录 %s 时出错，跳过这一行", row.get("id"))
            if skipped:                              # 有的行发不了订单帧（撤止损单的行没有方向）：补一个刷新
                self._bus.publish(ReconcileCompleted(kind="positions", status="ok", at_ms=now))
        finally:
            if self._marks is not None:              # 不管各行处理得怎么样，基线都设成这次读到的最大编号
                self._marks["order_event_id"] = upto

    def _order_frame(self, row: dict, now: int) -> bool:
        """为一条下单记录发 ``OrderStateChanged``。币种或方向是空（或方向不认识）的行发不了，返回假。"""
        symbol, side = row.get("symbol"), row.get("position_side")
        if not isinstance(symbol, str) or not symbol or side not in (PositionSide.LONG.value, PositionSide.SHORT.value):
            return False
        state = "REJECTED" if row.get("error") or row.get("result") == "failed" else "FILLED"
        ts_ms = _as_int(row.get("ts_ms"))
        self._bus.publish(OrderStateChanged(
            client_order_id=row.get("client_order_id") or f"engine-order-{row.get('id')}", state=state,
            intent_id=None, symbol=to_raw_symbol(symbol), position_side=PositionSide(side),
            at_ms=now if ts_ms is None else ts_ms))
        return True

    def _position_map(self, snap: EngineSnapshot) -> dict[int, tuple[str, PositionSide, int, int | None]]:
        """这次快照里的持仓：编号 → (币种, 方向, 版本, 更新时间)。换算不了的行只影响它自己。
        编号、币种、方向、版本取自 ``views.position_record``，和 /positions 给出的是同一个换算。"""
        found: dict[int, tuple[str, PositionSide, int, int | None]] = {}
        for row in snap.positions:
            try:
                record = views.position_record(row)
                found[record.id] = (record.symbol, record.side, record.version, _as_int(row.get("updated_ms")))
            except Exception:
                log.exception("引擎监视：持仓行换算不了，跳过：%s %s", row.get("symbol"), row.get("side"))
        return found

    def _frames_positions(self, positions: dict, now: int) -> None:
        previous, self._positions = self._positions, positions
        for number, (symbol, side, version, updated_ms) in positions.items():
            try:
                before = previous.get(number)
                if before is not None and before[2] == version:
                    continue
                self._bus.publish(PositionChanged(
                    position_id=number, symbol=symbol, side=side,
                    cause="engine_open" if before is None else "engine_update", version=version,
                    at_ms=now if updated_ms is None else updated_ms))
            except Exception:
                log.exception("引擎监视：比较持仓 %s 时出错", number)
        for number, (symbol, side, *_rest) in previous.items():
            try:
                if number not in positions:
                    self._bus.publish(PositionClosed(position_id=number, symbol=symbol, side=side,
                                                     exit_reason="unknown", at_ms=now))
            except Exception:
                log.exception("引擎监视：比较持仓 %s 时出错", number)


    # ------------------------------------------------------------ 第二阶段 K-6：交易层告警

    def _threshold(self, key: str) -> int:
        default = TRADING_DEFAULTS[key]
        if self._config_get is None:
            return default
        try:
            value = self._config_get(key)
        except Exception:
            return default
        return value if _as_int(value) is not None and value > 0 else default

    async def _check_trading(self, snap: EngineSnapshot, now: int) -> None:
        if not snap.available or snap.pointer is None:
            return
        pointer = snap.pointer
        dry = pointer.mode == "dry"
        expect = (pointer.mode, pointer.db_file, pointer.boot_id)
        ident = (pointer.mode, pointer.db_file)
        self._alert_mode = pointer.mode
        self._sent_keys = {key: until for key, until in self._sent_keys.items() if until > now}
        max_gate = _as_int(snap.marks.get("gate_event_id")) or 0          # 空表的最大编号是 None：按 0
        max_order = _as_int(snap.marks.get("order_event_id")) or 0
        summary = False
        try:
            if self._alert_marks is None:
                summary = await self._first_alert_read(snap, now, max_gate, max_order, expect)
            elif (ident != self._alert_ident or max_gate < self._alert_marks["gate_event_id"]
                  or max_order < self._alert_marks["order_event_id"]):
                await self._switch_ledger(pointer.started_ms - BACKFILL_LEAD_MS, ident, expect)
            if self._alert_marks is None:
                return
            gate_pages = await self._fetch_pages("gate_events_after", "gate_event_id", max_gate, expect)
            order_pages = await self._fetch_pages("order_events_alert_after", "order_event_id", max_order, expect)
        except EngineLedgerUnavailable as exc:
            # pointer_mismatch：快照之后引擎换了账本——这一次整段不处理、水位不动，下一次按换账本处理
            log.info("引擎监视：交易层告警这一次跳过（%s）", exc.reason)
            return
        for rows in gate_pages:
            guard_noted = False                      # 这一页新登记过 guard_error（K-C-2：只有这时才判系统性）
            for row in rows:
                try:
                    guard_noted = self._gate_alert(row, snap, now, dry) or guard_noted
                except Exception:
                    log.exception("引擎监视：拦截事件 %s 的告警出错，跳过这一行", row.get("id"))
            self._alert_marks["gate_event_id"] = max(self._alert_marks["gate_event_id"],
                                                     max(_as_int(row.get("id")) or 0 for row in rows))
            if not guard_noted:
                # 只有别的事件的一页不判：否则某一轮出过 ≥3 个币之后，累计一直满足条件，之后每个小时随便读到一页事件
                # （每轮都会写的 exchange_rule 等）就以新的小时键再发一条早已过去的 CRITICAL
                continue
            try:
                self._guard_systemic(now, dry)
            except Exception:
                log.exception("引擎监视：判系统性的 guard_error 时出错")
        for rows in order_pages:
            for row in rows:
                try:
                    self._order_alert(row, now, dry)
                except Exception:
                    log.exception("引擎监视：下单记录 %s 的告警出错，跳过这一行", row.get("id"))
            self._alert_marks["order_event_id"] = max(self._alert_marks["order_event_id"],
                                                      max(_as_int(row.get("id")) or 0 for row in rows))
        await self._state_alerts(snap, now, dry, summary)
        await self._persist_marks(pointer, now)

    async def _first_alert_read(self, snap: EngineSnapshot, now: int, max_gate: int, max_order: int,
                                expect: tuple) -> bool:
        """内核起来后第一次读到账本：定告警水位（⓪）。返回真表示「只记水位、不补发」（要发启动时已有的摘要）。"""
        pointer = snap.pointer
        ident = (pointer.mode, pointer.db_file)
        saved = None
        if self._marks_file is not None:
            saved = await asyncio.to_thread(_read_json, self._marks_file)
        valid = (isinstance(saved, dict) and isinstance(saved.get("mode"), str) and isinstance(saved.get("db_file"), str)
                 and _as_int(saved.get("gate_event_id")) is not None and _as_int(saved.get("order_event_id")) is not None)
        if valid:
            same = (saved["mode"], saved["db_file"]) == ident
            if same and saved["gate_event_id"] <= max_gate and saved["order_event_id"] <= max_order:
                self._alert_marks = {"gate_event_id": saved["gate_event_id"], "order_event_id": saved["order_event_id"]}
                self._alert_ident = ident
                self._saved_marks = self._marks_doc_key(pointer)
                return False
            start = pointer.started_ms - BACKFILL_LEAD_MS
            saved_ms = _as_int(saved.get("saved_ms"))
            if saved_ms is not None:
                start = min(start, saved_ms)
            await self._switch_ledger(start, ident, expect)
            return False
        if pointer.mode == "dry":                    # 第一次部署新内核：演练只记水位，不补发（演练账本有数百条历史事件）
            self._alert_marks = {"gate_event_id": max_gate, "order_event_id": max_order}
            self._alert_ident = ident
            return True
        await self._switch_ledger(pointer.started_ms - BACKFILL_LEAD_MS, ident, expect)
        return False

    async def _switch_ledger(self, start_ms: int, ident: tuple[str, str], expect: tuple) -> None:
        """换账本：重定告警水位为 ``start_ms`` 之前的最大编号（补处理这之后的全部事件与下单记录）。
        发帧水位重置（见下）、清空自有去重表和 guard_error 的累计。读到 pointer_mismatch 时什么都不改，下一次再来。"""
        gate = await self._engine.read("gate_event_id_before", start_ms, expect=expect)
        order = await self._engine.read("order_event_id_before", start_ms, expect=expect)
        self._alert_marks = {"gate_event_id": int(gate), "order_event_id": int(order)}
        self._alert_ident = ident
        # 发帧水位重置（§10 R-15，K-6 ⓪ 以它为准）：各项都是 None 的字典，但下单记录一项取这次算出的告警补处理起点，
        # 发帧那一步从这里接着比，切到真实后订单帧、轮次帧不会被旧账本的大编号挡住；内核启动走这条路时也不会把账本最早
        # 的约 50 条旧下单记录重发成帧（K-S-4）。不整个置成 None：那样下一次检查会被当作「第一次读到账本」只记基线，
        # 换账本后紧接着写进新账本的下单记录就不发帧了（现有用例 test_bridge_watch 的「换到编号更小的另一本账本」守着
        # 这一点）。起点是 0（这个时刻之前没有下单记录）时记 None：发帧那一步按 ``or 0`` 取起点，两者完全等价
        self._marks = {"finished_cycle_id": None, "account_snapshot_id": None, "order_event_id": int(order) or None}
        self._sent_keys.clear()
        self._guard_errors.clear()
        self._stop_summary_pending = False           # 换了账本：补处理覆盖新账本，旧账本的「启动时已有」摘要作废
        self._trade_state.clear()
        log.info("引擎账本换成了 %s/%s，告警从引擎启动时刻起补处理", ident[0], ident[1])

    async def _fetch_pages(self, method: str, mark: str, upto: int, expect: tuple) -> list[list[dict]]:
        pages: list[list[dict]] = []
        after = self._alert_marks[mark]
        for _ in range(ALERT_MAX_PAGES):
            if after >= upto:
                break
            rows = await self._engine.read(method, after, upto_id=upto, limit=ALERT_PAGE, expect=expect)
            if not rows:
                break
            pages.append(rows)
            after = max(_as_int(row.get("id")) or after for row in rows)
        return pages

    def _send(self, level: AlertLevel, kind: str, text: str, now: int, dry: bool, *, key: str | None = None,
              period: str | None = None, at_ms: int | None = None, table: bool = True,
              notifier_key: str | None = None, event_id: int | None = None) -> bool:
        """发一条交易层告警。``key`` 是约定的去重键，经自有去重表（``period`` 是 ``day``/``hour``/``None``=只发一次）；
        ``table=False`` 的行不经过这张表。``event_id``（§10 R-13，适用范围按 R-18 ② 收窄）：由事件驱动、约定键里
        没有任何唯一成分的行传事件编号，自有表的键是「约定键#事件编号」（同一个币以后再出的同类事件照样告警，补处理
        重叠时同一事件不重复）；哪些行传由 ``_gate_alert`` 的 ``send`` 判定。
        传给 ``Notifier`` 的第二道去重键是「账本模式:」加自有表的那个键（§10 R-14：它的 300 秒去重跨账本，演练发过的
        同键不能挡住切真实后的第一条；§10 R-18 ①：带了事件编号的行第二道键也带，否则补处理或分页积压时同一约定键的
        两条不同事件落在同一次检查里，第二条会被 300 秒去重丢掉、也不进告警账本）；自有表的键不加模式（换账本时整表
        清空）。演练账本：CRITICAL 降为 WARNING、文字前加「演练：」。"""
        own = key if key is None or event_id is None else f"{key}#{event_id}"
        if own is not None and table:
            until = self._sent_keys.get(own)
            if until is not None and until > now:
                return False
            if period is None:
                expires = now + _ONCE_TTL_MS
            else:
                expires = max(_period_end(at_ms if at_ms is not None else now, period), now + _PERIOD_MIN_TTL_MS)
            self._sent_keys[own] = expires
        if dry:
            if level is AlertLevel.CRITICAL:
                level = AlertLevel.WARNING
            text = "演练：" + text
        second = own if own is not None else notifier_key
        if second is not None:
            second = f"{self._alert_mode or ('dry' if dry else 'live')}:{second}"
        self._notifier.raise_alert(level, kind, text, dedupe_key=second)
        return True

    @staticmethod
    def _event_text(base: str, detail: Any, ts_ms: int | None, now: int) -> str:
        text = base
        shown = _redact(detail)[:200]
        if shown:
            text += f"（{shown}）"
        if ts_ms is not None and ts_ms < now - STALE_EVENT_MS:
            text += f"（事件时间 UTC {_utc_minute(ts_ms)}，补发）"
        return text

    def _gate_alert(self, row: dict, snap: EngineSnapshot, now: int, dry: bool) -> bool:
        """① 一行拦截事件 → 按约定的表告警（其余原因不告警）。返回真表示这一行登记进了 guard_error 的跨检查累计
        （K-C-2：调用方只在一页里确实新登记过时才判系统性）。"""
        reason, detail = row.get("reason"), row.get("detail")
        ts_ms = _as_int(row.get("ts_ms"))
        at = ts_ms if ts_ms is not None else now
        symbol = to_raw_symbol(row.get("symbol")) if isinstance(row.get("symbol"), str) and row.get("symbol") else "-"
        tokens = _tokens(detail)
        side = tokens.get("side", "")
        side_text = _SIDE_TEXT.get(side, side or "-")
        unverified = isinstance(detail, str) and "mapping=unverified" in detail
        cycle = _as_int(row.get("cycle_id"))
        row_id = _as_int(row.get("id"))
        crit, warn, info = AlertLevel.CRITICAL, AlertLevel.WARNING, AlertLevel.INFO

        def send(level: AlertLevel, kind: str, base: str, key: str | None, period: str | None = None,
                 unique: tuple = ()) -> None:
            # §10 R-13（适用范围按 R-18 ② 收窄）：只有约定键里没有任何唯一成分的行，自有去重表和传给 Notifier 的第二道
            # 键才加「#事件编号」。唯一成分：period（键里的 UTC 日 / 小时），以及 unique 列出的单号、真实 cid、轮次、
            # 启动编号（取到的值是 '-' 时不算）；delivery_ms、trigger_ms 只出现在 ③ 状态类行，不经过这里
            plain = period is None and not any(_unique_part(value) for value in unique)
            self._send(level, kind, self._event_text(base, detail, ts_ms, now), now, dry, key=key, period=period,
                       at_ms=at, event_id=row_id if plain else None)

        if reason == "open_outcome_unknown":
            verify, cid = tokens.get("verify", "-"), tokens.get("cid", "-")
            if verify == "not_filled":
                send(info, "engine_open_outcome_unknown",
                     f"{symbol} 开仓请求结果不明，交易所核实：not_filled（没有成交，没有暂停该币）",
                     f"open_outcome_unknown:{symbol}:{cid}", unique=(cid,))
            else:
                send(crit, "engine_open_outcome_unknown",
                     f"{symbol} 开仓请求结果不明，交易所核实：{verify}。该币已暂停新开，核实有结论后自动解除；"
                     "账户里若多出这笔仓，请看「账户有、引擎没记录」", f"open_outcome_unknown:{symbol}:{cid}", unique=(cid,))
        elif reason == "fill_mismatch":
            cid = tokens.get("cid", "-")
            send(crit, "engine_fill_mismatch", f"{symbol} 开仓成交数量与申请不符，已暂停该币新开",
                 f"fill_mismatch:{symbol}:{cid}", unique=(cid,))
        elif reason == "stop_missing":
            base = (f"{symbol} {side_text} 的止损单在交易所上找不到，而仓位还在：这笔仓目前没有交易所止损单保护"
                    "（系统不会自动补挂）")
            stop_id = tokens.get("stop_id", "-")
            key = f"stop_missing:{symbol}:{side.lower() or '-'}:{stop_id}"
            if unverified:
                base += "（止损单号对应关系还没核实，见「止损单号对应关系可疑」那一条）"
                key += ":unverified"
            send(warn if unverified else crit, "engine_stop_missing", base, key, unique=(stop_id,))
        elif reason == "foreign_order":
            kind_tag = tokens.get("kind", "")
            base = f"交易所上有一张不是引擎下的挂单：{symbol} {tokens.get('type', '-')} {tokens.get('side', '-')}"
            order_id = tokens.get("id", "-")
            key = f"foreign_order:{order_id}"
            # 约定原文（§10 R-16：K-C-4 第 (2) 条改回）：演练时只把「已暂停该币新开」换成「（演练不暂停）」，
            # 「（系统不会自动撤单）」照留；对应关系没核实时，演练、真实都用约定那一句
            if unverified and kind_tag == "algo":
                base += "；止损单号对应关系还没核实，这一条只记录、没有暂停该币"
            elif dry:
                base += "；（演练不暂停）（系统不会自动撤单）"
            else:
                base += "；已暂停该币新开（系统不会自动撤单）"
            if unverified:
                key += ":unverified"
            send(warn if unverified else crit, "engine_foreign_order", base, key, unique=(order_id,))
        elif reason == "algo_id_mapping_suspect":
            boot = snap.pointer.boot_id if snap.pointer is not None else "-"
            send(crit, "engine_algo_id_mapping_suspect",
                 f"引擎记录的止损单号在交易所条件单列表里找不到（{tokens.get('missing', '?')} 条）：要么止损单确实不在，"
                 "要么单号对应关系与预期不符。系统没有暂停任何币、不会撤单或补挂；请项目总开发师用只读检查工具核对",
                 f"algo_id_mapping_suspect:{boot}", unique=(boot,))
        elif reason == "stale_stop_pending":
            order_id = tokens.get("id", "-")
            send(warn, "engine_stale_stop_pending",
                 f"{symbol} {side_text} 有一张引擎要撤而没撤掉的旧止损单仍挂在交易所上（{order_id}）：同方向再开仓时它可能按"
                 "旧触发价平仓；原策略会在下次开仓或换挂时重试撤单，系统不会自动撤", f"stale_stop_pending:{symbol}:{order_id}",
                 unique=(order_id,))
        elif reason == "qty_mismatch":
            tail = "（演练不暂停）" if dry else "，已暂停该币新开"
            send(crit, "engine_qty_mismatch", f"{symbol} {side_text} 引擎记录的数量与交易所不一致{tail}",
                 f"qty_mismatch:{symbol}:{side.lower() or '-'}")
        elif reason == "positions_read_failed":
            send(crit, "engine_positions_read_failed",
                 f"{symbol} 读持仓失败且没有本轮快照：原策略可能把它当成已平仓（删记录、撤止损单），请到 Binance 核对",
                 f"positions_read_failed:{symbol}")
        elif reason == "liq_before_stop":
            send(crit, "engine_liq_before_stop", f"{symbol} {side_text} 的强平价在止损价之前：价格先到强平价",
                 f"liq_before_stop:{symbol}:{side.lower() or '-'}")
        elif reason == "unrecorded_exit":
            send(crit, "engine_unrecorded_exit", f"{symbol} {side_text} 的平仓在引擎中断时没有记账，已补记一笔（估算）",
                 f"unrecorded_exit:{symbol}:{side.lower() or '-'}")
        elif reason == "position_mode_mismatch":
            send(crit, "engine_position_mode_mismatch", "交易所以「持仓方向与账户设置不符」拒单：账户可能被改成了单向持仓",
                 "position_mode_mismatch")
        elif reason == "open_holds_unreadable":
            send(crit, "engine_open_holds_unreadable", "引擎启动时暂停表读不出来，已按空表开始：之前暂停的币可能已恢复新开",
                 "open_holds_unreadable")
        elif reason == "positions_from_snapshot":
            send(warn, "engine_positions_from_snapshot", "本轮读持仓失败或限频，改用轮前快照回答",
                 f"positions_from_snapshot:{cycle if cycle is not None else '-'}", unique=(cycle,))
        elif reason == "exchange_rule":
            if tokens.get("rule") == "no_market":
                return False                         # 合约取不到由 held_no_market 和名单同步各自说明
            send(warn, "engine_exchange_rule", f"{symbol} 按当前金额不满足交易所下单规则，跳过开仓（不会提高金额）",
                 f"exchange_rule:{symbol}:{_utc_day(at)}", "day")
        elif reason == "data_stale":
            send(warn, "engine_data_stale", f"{symbol} 本轮 K 线过期，跳过开仓", f"data_stale:{symbol}:{_utc_day(at)}", "day")
        elif reason == "leverage_mismatch":
            send(warn, "engine_leverage_mismatch", f"{symbol} 的交易所设置不符合期望值或读不到，跳过开仓",
                 f"leverage_mismatch:{symbol}:{_utc_day(at)}", "day")
        elif reason in ("margin_insufficient", "margin_halt"):
            send(warn, "engine_margin_insufficient", "可用保证金不足，本轮停止新开仓",
                 f"margin:{cycle if cycle is not None else '-'}", unique=(cycle,))     # 每轮一条（§10 R-18 ②）
        elif reason == "guard_error":
            send(warn, "engine_guard_error", "系统保护检查出错，按不开仓处理（看引擎日志）",
                 f"guard_error:{_utc_hour(at)}", "hour")
            if cycle is not None:
                self._guard_errors.setdefault(cycle, set()).add(symbol)
                for old in sorted(self._guard_errors)[:-2]:      # 只留最近两个轮次号
                    self._guard_errors.pop(old, None)
                return True
        elif reason == "held_no_market":
            send(warn, "engine_held_no_market", f"{symbol} 有持仓但合约已不可交易：持仓照常由原策略管理",
                 f"held_no_market:{symbol}:{_utc_day(at)}", "day")
        elif reason in _READ_WHAT:
            parts = detail.split() if isinstance(detail, str) else []
            name = (parts[1] if reason == "open_orders_read_failed" and len(parts) > 1 else (parts[0] if parts else "-"))
            send(warn, "engine_read_failed", f"引擎读取 {_READ_WHAT[reason]} 失败（{name}）",
                 f"read_failed:{reason}:{_utc_hour(at)}", "hour")
        elif reason == "open_hold_cleared":
            self._send(info, "engine_open_hold_cleared",
                       self._event_text(f"{symbol} 的暂停已解除（{tokens.get('by', '-')}）", detail, ts_ms, now),
                       now, dry, key=None, table=False)
        return False

    def _guard_systemic(self, now: int, dry: bool) -> None:
        """同一轮 ≥3 个币，或最新一轮与它前一轮（轮次号相差 1）都有 guard_error → 系统性（跨多次检查累计）。
        只在一页事件里确实新登记过 guard_error 时调（K-C-2，审查给的改法 (1)）：条件过去之后不再按新的小时重发。"""
        if not self._guard_errors:
            return
        latest = max(self._guard_errors)
        newest = self._guard_errors[latest]
        previous = self._guard_errors.get(latest - 1)
        if len(newest) >= 3:
            cycles, symbols = 1, newest
        elif newest and previous:
            cycles, symbols = 2, newest | previous
        else:
            return
        self._send(AlertLevel.CRITICAL, "engine_guard_error_systemic",
                   f"系统保护检查连续出错（{cycles} 轮里 {len(symbols)} 个币），新开仓可能被整体挡住：请项目总开发师看引擎日志",
                   now, dry, key=f"guard_error_systemic:{_utc_hour(now)}", period="hour")

    def _order_alert(self, row: dict, now: int, dry: bool) -> None:
        """② 一条下单记录 → 平仓被拒、止损单被拒、开仓被拒的告警。"""
        category, result = row.get("category"), row.get("result")
        error = row.get("error") if isinstance(row.get("error"), str) else ""
        failed = result == "failed" or bool(error)
        if not failed or category not in ("open", "close", "stop_place"):
            return
        ts_ms = _as_int(row.get("ts_ms"))
        at = ts_ms if ts_ms is not None else now
        symbol = to_raw_symbol(row.get("symbol")) if isinstance(row.get("symbol"), str) and row.get("symbol") else "-"
        codes = set(_CODE_RE.findall(error))
        shown = _redact(error)[:120]

        def text(base: str) -> str:
            if ts_ms is not None and ts_ms < now - STALE_EVENT_MS:
                base += f"（事件时间 UTC {_utc_minute(ts_ms)}，补发）"
            return base

        if category == "close" and "-2022" in codes:
            self._send(AlertLevel.WARNING, "engine_close_rejected_reduceonly",
                       text(f"{symbol} 平仓单被交易所以 -2022 拒绝：原策略按「仓已不在」处理，请到 Binance 核对这笔仓（{shown}）"),
                       now, dry, key=f"close_rejected_reduceonly:{symbol}:{_utc_day(at)}", period="day", at_ms=at)
        elif category in ("close", "stop_place"):
            kind = "engine_close_failed" if category == "close" else "engine_stop_place_failed"
            what = "平仓单" if category == "close" else "止损单"
            self._send(AlertLevel.CRITICAL, kind, text(f"{symbol} {what}被拒：{shown}"), now, dry,
                       key=f"{kind}:{symbol}:{_utc_hour(at)}", period="hour", at_ms=at)
        elif "-1021" in codes:
            self._send(AlertLevel.WARNING, "engine_clock_rejected",
                       text(f"{symbol} 开仓单因时间戳超出接收窗口被拒（-1021）：本机时钟可能有偏差（{shown}）"), now, dry,
                       key=f"clock_rejected:{_utc_hour(at)}", period="hour", at_ms=at)
        elif "-2019" in codes:
            return                                   # 保证金不足的开仓：margin_halt 已报
        else:
            self._send(AlertLevel.WARNING, "engine_open_rejected", text(f"{symbol} 开仓单被拒：{shown}"), now, dry,
                       key=f"open_rejected:{symbol}:{_utc_day(at)}", period="day", at_ms=at)

    async def _state_alerts(self, snap: EngineSnapshot, now: int, dry: bool, summary: bool) -> None:
        """③ 状态类条件：每一项各自兜底。"""
        for name, work in (("启动时的暂停表", lambda: self._startup_summary(snap, now, dry, summary)),
                           ("扩展迁移失败", lambda: self._state_migration(snap, now, dry)),
                           ("新完成的一轮", lambda: self._state_cycle(snap, now, dry)),
                           ("未记录仓位", lambda: self._state_untracked(snap, now, dry)),
                           ("账本错误次数", lambda: self._state_ledger_errors(snap, now, dry)),
                           ("成交回补积压", lambda: self._state_backfill(snap, now, dry)),
                           ("一轮迟到", lambda: self._state_overdue(snap, now, dry)),
                           ("名单为空", lambda: self._state_list_empty(now, dry)),
                           ("合约清单", lambda: self._state_rules(snap, now, dry))):
            try:
                result = work()
                if asyncio.iscoroutine(result):
                    await result
            except EngineLedgerUnavailable as exc:
                log.info("引擎监视：状态类告警「%s」这一次跳过（%s）", name, exc.reason)
            except Exception:
                log.exception("引擎监视：状态类告警「%s」出错", name)

    def _startup_summary(self, snap: EngineSnapshot, now: int, dry: bool, summary: bool) -> None:
        """③ 「启动时已有」的两种摘要。都要等内容可采信（不是 None）才做、做了才算数（K-S-5）：内核和引擎同时起来时，
        内核第一次读到账本可能早于引擎重写能力标记，那时暂停表、止损缺失都是 null，不能就此当成「发过了」。
        - 暂停表不空：本内核进程只发一次。
        - 止损缺失：只在 ⓪ 退回「只记水位、不补发」时做（``summary`` 为真的那一次登记，之后等到可采信再做）；
          从持久化水位接着读、或按换账本补处理时，事件本身会补发，不做（换账本时作废）。"""
        if summary:
            self._stop_summary_pending = True
        if not self._holds_present_done:
            holds = views._ev_open_holds(snap)
            if holds is not None:
                self._holds_present_done = True
                if holds:
                    names = "、".join(str(item.get("symbol")) for item in holds)
                    self._send(AlertLevel.WARNING, "engine_open_holds_present",
                               f"内核启动时，引擎暂停表里已有 {len(holds)} 个币：{names}", now, dry, table=False,
                               notifier_key="engine_open_holds_present")
        if not self._stop_summary_pending:
            return
        missing = views._ev_stop_missing(snap)
        if missing is None:
            return                                   # 还不可采信：下一次检查再看
        self._stop_summary_pending = False
        for item in missing:
            unverified = item.get("mapping") == "unverified"
            symbol, side = item.get("symbol") or "-", str(item.get("side") or "").lower()
            key = f"stop_missing:{symbol}:{side or '-'}:{item.get('stop_order_id') or '-'}"
            base = (f"{symbol} {_SIDE_TEXT.get(side, side or '-')} 的止损单在交易所上找不到，而仓位还在："
                    "这笔仓目前没有交易所止损单保护（系统不会自动补挂）")
            if unverified:
                base += "（止损单号对应关系还没核实，见「止损单号对应关系可疑」那一条）"
                key += ":unverified"
            self._send(AlertLevel.WARNING if unverified else AlertLevel.CRITICAL, "engine_stop_missing", base, now,
                       dry, key=key)

    def _state_migration(self, snap: EngineSnapshot, now: int, dry: bool) -> None:
        error = snap.state.get("ledger_ext_error")
        if not isinstance(error, str) or not views._written_by_current(snap, "ledger_ext_error"):
            return
        boot = snap.pointer.boot_id if snap.pointer is not None else "-"
        self._send(AlertLevel.WARNING, "engine_ledger_migration_failed",
                   f"引擎账本扩展列迁移失败（{_redact(error)[:200]}）：成本、逐笔扩展字段不记录，交易和平仓不受影响；"
                   "下次引擎启动会再试", now, dry, key=f"ledger_migration_failed:{boot}")

    async def _state_cycle(self, snap: EngineSnapshot, now: int, dry: bool) -> None:
        cycle = snap.cycle
        if not isinstance(cycle, dict) or cycle.get("finished_ms") is None:
            return
        cycle_id = _as_int(cycle.get("cycle_id"))
        if cycle_id is None:
            return
        seen = self._trade_state.get("cycle_id")
        self._trade_state["cycle_id"] = cycle_id
        if seen is None or cycle_id <= seen:
            return                                   # 第一次只记基线；没有新完成的一轮
        threshold = self._threshold("engine_alert_consecutive_cycles")
        note = cycle.get("note") if isinstance(cycle.get("note"), str) else ""
        counts = self._trade_state.setdefault("cycle_counts", {})
        for problem in _CYCLE_PROBLEMS:
            counts[problem] = counts.get(problem, 0) + 1 if problem in note else 0
            if counts[problem] == threshold:
                self._send(AlertLevel.WARNING, "engine_cycle_problem",
                           f"引擎连续 {threshold} 轮出现 {problem}（最近一轮 {cycle_id}）", now, dry, table=False,
                           notifier_key=f"engine_cycle_problem:{problem}")
        pointer = snap.pointer                       # K-S-6：绑定快照对应的账本；读到 pointer_mismatch 由 _state_alerts 跳过
        expect = None if pointer is None else (pointer.mode, pointer.db_file, pointer.boot_id)
        rows = await self._engine.read("symbol_errors_recent", cycles=threshold, min_count=threshold, expect=expect)
        for row in rows:
            symbol = to_raw_symbol(row.get("symbol")) if isinstance(row.get("symbol"), str) else "-"
            self._send(AlertLevel.WARNING, "engine_symbol_errors",
                       f"{symbol} 最近 {threshold} 轮里出错 {row.get('n')} 次（看任务页的错误说明）", now, dry,
                       key=f"symbol_errors:{symbol}:{_utc_day(now)}", period="day")

    def _state_untracked(self, snap: EngineSnapshot, now: int, dry: bool) -> None:
        account_id = _as_int(snap.marks.get("account_snapshot_id"))
        seen = self._trade_state.get("account_id")
        self._trade_state["account_id"] = account_id
        if account_id is None or seen is None or account_id <= seen:
            return
        account = snap.account if isinstance(snap.account, dict) else {}
        bad = bool(views.untracked_items(snap)) or bool(account.get("anomalies"))
        count = self._trade_state.get("untracked_count", 0) + 1 if bad else 0
        self._trade_state["untracked_count"] = count
        threshold = self._threshold("engine_alert_consecutive_cycles")
        if count == threshold:
            self._send(AlertLevel.WARNING, "engine_untracked",
                       f"连续 {threshold} 个账户快照里有引擎没记录的仓位或持仓异常（看风险中心、持仓页的「账户有、引擎没记录」）",
                       now, dry, table=False, notifier_key="engine_untracked")

    def _state_ledger_errors(self, snap: EngineSnapshot, now: int, dry: bool) -> None:
        value = snap.state.get("ledger_errors")
        try:
            errors = int(value) if value is not None else None
        except (TypeError, ValueError):
            errors = None
        seen = self._trade_state.get("ledger_errors")
        self._trade_state["ledger_errors"] = errors
        if errors is None or seen is None or errors <= seen:
            return
        self._send(AlertLevel.WARNING, "engine_ledger_errors", f"引擎账本错误次数增加到 {errors}（看引擎日志）", now, dry,
                   table=False, notifier_key="engine_ledger_errors")

    def _cycle_tf_ms(self, snap: EngineSnapshot) -> int | None:
        tf = snap.cycle.get("timeframe") if isinstance(snap.cycle, dict) else None
        if not isinstance(tf, str) or tf not in TIMEFRAMES:
            try:
                tf = self._config_get("timeframe_short") if self._config_get is not None else None
            except Exception:
                tf = None
        if not isinstance(tf, str) or tf not in TIMEFRAMES:
            return None
        return interval_ms(tf)

    def _state_backfill(self, snap: EngineSnapshot, now: int, dry: bool) -> None:
        pending = views._ev_backfill_pending(snap)
        oldest = pending.get("oldest_ms") if isinstance(pending, dict) else None
        tf_ms = self._cycle_tf_ms(snap)
        if oldest is None or tf_ms is None:
            return
        limit = self._threshold("engine_alert_backfill_cycles") * tf_ms
        if now - oldest > limit:
            self._send(AlertLevel.WARNING, "engine_backfill_pending",
                       f"成交回补积压：{pending.get('symbols')} 个币，最早从 {_utc_minute(oldest)} UTC 起还没补齐", now, dry,
                       key=f"backfill_pending:{_utc_hour(now)}", period="hour")

    def _state_overdue(self, snap: EngineSnapshot, now: int, dry: bool) -> None:
        if views.link_of(snap, now)[0] != "ok" or not isinstance(snap.cycle, dict):
            return
        trigger = _as_int(snap.cycle.get("trigger_ms"))
        tf_ms = self._cycle_tf_ms(snap)
        if trigger is None or tf_ms is None:
            return
        if now - trigger > tf_ms + self._threshold("engine_alert_cycle_overdue_min") * 60_000:
            self._send(AlertLevel.WARNING, "engine_cycle_overdue",
                       f"引擎的上一轮触发于 {_utc_minute(trigger)} UTC，下一轮迟到了：引擎在、但没有按周期跑", now, dry,
                       key=f"cycle_overdue:{trigger}")

    def _state_list_empty(self, now: int, dry: bool) -> None:
        status = self._engine.writer.status
        empty = status.get("watchlist_valid") is True and status.get("watchlist_members") == 0
        if not empty:
            self._trade_state.pop("list_empty_since", None)
            self._trade_state.pop("list_empty_sent", None)
            return
        since = self._trade_state.setdefault("list_empty_since", now)
        minutes = self._threshold("engine_alert_list_empty_min")
        if now - since >= minutes * 60_000 and not self._trade_state.get("list_empty_sent"):
            self._trade_state["list_empty_sent"] = True
            self._send(AlertLevel.WARNING, "engine_list_empty", f"名单有效但已经 {minutes} 分钟没有成员：引擎不会新开仓",
                       now, dry, table=False, notifier_key="engine_list_empty")

    def _state_rules(self, snap: EngineSnapshot, now: int, dry: bool) -> None:
        rules = self._rules
        if rules is None:
            return
        refreshed = getattr(rules, "refreshed_ms", None)
        hours = self._threshold("engine_alert_rules_stale_h")
        if refreshed is None or now - refreshed > hours * 3_600_000:
            shown = "从没刷新过" if refreshed is None else f"上次刷新于 {_utc_minute(refreshed)} UTC"
            self._send(AlertLevel.WARNING, "kernel_rules_stale", f"内核的合约清单超过 {hours} 小时没有刷新（{shown}）",
                       now, dry, key=f"rules_stale:{_utc_hour(now)}", period="hour")
        for symbol in sorted({to_raw_symbol(row.get("symbol")) for row in snap.positions
                              if isinstance(row.get("symbol"), str)}):
            instrument = rules.get(symbol)
            if instrument is None or not getattr(instrument, "delivery_scheduled", False):
                continue
            self._send(AlertLevel.WARNING, "engine_held_delivery_scheduled",
                       f"{symbol} 已排定于 {_utc_minute(instrument.delivery_ms)} UTC 下架/交割，持仓不会被系统平掉，请人工处理",
                       now, dry, key=f"held_delivery:{symbol}:{instrument.delivery_ms}")

    def _marks_doc_key(self, pointer: Any) -> tuple:
        marks = self._alert_marks or {}
        return (pointer.mode, pointer.db_file, pointer.boot_id, marks.get("gate_event_id"), marks.get("order_event_id"))

    async def _persist_marks(self, pointer: Any, now: int) -> None:
        """水位变了才写；写之前先等已入队的告警落账（超时、出错、告警器没有 settle → 这一次不写）。"""
        if self._marks_file is None or self._alert_marks is None:
            return
        key = self._marks_doc_key(pointer)
        if key == self._saved_marks:
            return
        settle = getattr(self._notifier, "settle", None)
        try:
            if settle is None:
                raise asyncio.TimeoutError("告警器没有 settle")
            await asyncio.wait_for(settle(), timeout=MARKS_SETTLE_TIMEOUT_S)
        except Exception:
            log.info("引擎监视：告警还没落账完，这一次不写告警水位文件（下一次检查再试）")
            return
        document = {"mode": pointer.mode, "db_file": pointer.db_file, "boot_id": pointer.boot_id,
                    "gate_event_id": self._alert_marks["gate_event_id"],
                    "order_event_id": self._alert_marks["order_event_id"], "saved_ms": now}
        try:
            await asyncio.to_thread(self._write_marks, document)
        except Exception:
            if self._marks_log_ms is None or now - self._marks_log_ms >= MARKS_LOG_EVERY_MS:
                self._marks_log_ms = now
                log.exception("引擎监视：告警水位文件写不进去：%s", self._marks_file)
            return
        self._saved_marks = key

    def _write_marks(self, document: dict) -> None:
        atomic_write_json(self._marks_file, document)
        os.chmod(self._marks_file, 0o600)

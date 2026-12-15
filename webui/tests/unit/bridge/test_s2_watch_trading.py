"""第二阶段 S2-T-75（约定 K-6，WP-13）：引擎监视的交易层告警。

覆盖：① 闸门事件逐行（种类、级别、去重键、文字）；演练降级与「演练：」前缀；水位不重报；② 下单记录；③ 状态类（连续轮计数、
空名单、合约清单过期、迟到、下架、回补积压、账本错误次数、迁移失败）；⓪ 告警水位与账本身份（换账本、内核重启、没有水位文件、
身份不同、编号变小、分页）；系统性 guard_error 的跨检查累计；自有去重表；快照之后换账本；补发标时间；先落账再写水位文件。
K 层修复第 1 轮补的：系统性 guard_error 条件过去之后不再按小时重发（K-C-2）；自有表按「约定键#事件编号」（§10 R-13：同币同方向
相隔 1 天的 qty_mismatch、cid=- 的 not_filled→read_failed）；传给告警器的键带账本模式、换账本用例改用带 300 秒去重的替身
（§10 R-14）；内核启动走换账本分支不重发最早的旧下单记录帧（§10 R-15）；启动摘要等到可采信才做（K-S-5）；symbol_errors_recent
带 expect（K-S-6）；X-MBX-APIKEY 请求头打码（K-S-7）；演练 foreign_order 文字照约定原文（§10 R-16）。
K 层修复第 2 轮补的（§10 R-18）：加了事件编号的行，传给告警器的第二道键也带事件编号（内核停机后补处理时，同一约定键的两条
不同事件落在同一次检查里，两条都记下）；只有约定键里没有任何唯一成分的行才加事件编号（``margin:{轮次}`` 等恢复约定键：同一轮
两条保证金事件只告警一次）；表格用例逐行核对自有去重表的键。

真的账本（模型状态、告警器的替身）、写入器、读取器；引擎一侧是 ``bridge_kit`` 在 ``tmp_path`` 里建的假账本和指向文件；
时钟是 ``ManualClock``。测试不联网、不导入引擎的任何模块。
"""
from __future__ import annotations

import asyncio
import json
import os
import stat
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from bridge_kit import (
    HALF_HOUR_MS,
    T0,
    EngineLedgerKit,
    make_bridge_dirs,
    make_engine,
    order_row_close,
    order_row_open,
    order_row_stop_place,
    read_json,
    write_json,
    write_pointer,
)
from dmr_kernel.bridge import EngineBridge, bridge_layout
from dmr_kernel.bridge import watch as watch_module
from dmr_kernel.bridge.watch import EngineWatch
from dmr_kernel.bridge.writer import BridgeWriter, CommandChannel, WatchlistSource
from dmr_kernel.core.clock import ManualClock
from dmr_kernel.core.events import EventBus, OrderStateChanged
from dmr_kernel.core.modelstate import ModelStateService
from dmr_kernel.core.types import AlertLevel, Instrument
from dmr_kernel.ledger.engine_reader import EngineReader
from tests.support.ledger import temp_ledger
from tests.unit.listsync.listsync_world import FakeNotifier

D = Decimal
NOW = T0 + 5000                       # 2026-12-02T20:00:05Z
DAY = "2026-12-02"
HOUR = "2026-12-02T20"
CRIT, WARN, INFO = AlertLevel.CRITICAL, AlertLevel.WARNING, AlertLevel.INFO
CAPS = json.dumps(["s2_guard", "open_holds", "clear_open_hold", "per_symbol_notional", "exchange_orders_check",
                   "account_config", "kline_freshness", "margin_precheck", "cost_ledger_v2"])
KERNEL_BOOT = "k" + "cd" * 16


class Notifier(FakeNotifier):
    """记下告警；``settle`` 可以设成一直不返回（模拟落账卡住）。"""

    def __init__(self) -> None:
        super().__init__()
        self.hang = False
        self.settled = 0

    async def settle(self) -> None:
        self.settled += 1
        if self.hang:
            await asyncio.sleep(3600)


class DedupingNotifier(Notifier):
    """带 300 秒去重的告警替身（K 层修复第 1 轮，§10 R-14 / R-13 的用例用）：同一 ``dedupe_key`` 从最后一次「记下」起
    300 秒内再来就丢掉（照 ``alerts/notifier.py`` 的 ``_is_duplicate``：按告警器自己的时钟，不看级别、不看账本）。
    丢掉的记在 ``dropped`` 里，``alerts`` 里只有真正记下的。"""

    def __init__(self, clock: ManualClock, dedupe_s: int = 300) -> None:
        super().__init__()
        self.clock, self.dedupe_ms = clock, dedupe_s * 1000
        self.last: dict[str, int] = {}
        self.dropped: list[dict] = []

    def raise_alert(self, level, kind, message, *, dedupe_key=None) -> None:
        now = self.clock.now_ms()
        if dedupe_key is not None:
            last = self.last.get(dedupe_key)
            if last is not None and 0 <= now - last < self.dedupe_ms:
                self.dropped.append({"level": level, "kind": kind, "message": message, "dedupe_key": dedupe_key})
                return
            self.last[dedupe_key] = now
        super().raise_alert(level, kind, message, dedupe_key=dedupe_key)


class Rules:
    def __init__(self, refreshed_ms: int | None) -> None:
        self.refreshed_ms = refreshed_ms
        self.by_symbol: dict[str, Instrument] = {}

    def all(self) -> list:
        return list(self.by_symbol.values())

    def get(self, symbol: str) -> Instrument | None:
        return self.by_symbol.get(symbol)


def instrument(symbol: str, delivery_ms: int | None) -> Instrument:
    return Instrument(symbol=symbol, base=symbol[:-4], quote="USDT", contract_type="PERPETUAL", status="TRADING",
                      tick_size=D("0.001"), step_size=D("1"), min_qty=D("1"), min_notional=D("5"),
                      delivery_ms=delivery_ms)


class World:
    def __init__(self, tmp_path: Path, ledger, *, mode: str = "live", marks: bool = True,
                 notifier_dedupe_s: int = 0) -> None:
        self.tmp_path = tmp_path
        self.clock = ManualClock(NOW)
        self.ledger = ledger
        self.bus = EventBus()
        self.notifier = DedupingNotifier(self.clock, notifier_dedupe_s) if notifier_dedupe_s else Notifier()
        self.bridge_dir = make_bridge_dirs(tmp_path / "bridge")
        self.engine = make_engine(self.bridge_dir, mode=mode, heartbeat_ms=NOW)
        self.others: list[EngineLedgerKit] = []
        self.layout = bridge_layout(self.bridge_dir)
        self.config: dict[str, Any] = {
            "trade_notional_usdt": D("10"), "timeframe_short": "30m", "timeframe_long": "2h", "max_symbols": 30,
            "engine_capital_usdt": None, "engine_leverage_cap": D("10"), "trade_notional_max_usdt": D("100"),
            "engine_live_confirm": False, "engine_long_program": False, "trade_notional_by_symbol": {},
            "engine_expected_leverage_max": None, "engine_expected_margin_mode": None,
            "engine_expected_multi_assets": None, "engine_alert_list_empty_min": 180,
            "engine_alert_rules_stale_h": 3, "engine_alert_cycle_overdue_min": 2,
            "engine_alert_consecutive_cycles": 2, "engine_alert_backfill_cycles": 4}
        self.rules = Rules(NOW)
        self.modelstate = ModelStateService(ledger, self.bus, self.clock)
        self.lists = WatchlistSource(list_view=lambda: None, rules=self.rules, clock=self.clock)
        self.writer = BridgeWriter(layout=self.layout, clock=self.clock, bus=self.bus, ledger=ledger,
                                   notifier=self.notifier, modelstate=self.modelstate,
                                   config_get=self.config.__getitem__, watchlist=self.lists,
                                   kernel_boot_id=KERNEL_BOOT)
        self.facade = EngineBridge(layout=self.layout, clock=self.clock,
                                   reader=EngineReader(self.bridge_dir, now_ms=self.clock.now_ms), writer=self.writer,
                                   commands=CommandChannel(layout=self.layout, clock=self.clock),
                                   config_get=self.config.__getitem__, lists=self.lists, kernel_boot_id=KERNEL_BOOT)
        self.marks_file = tmp_path / "var" / "kernel" / "engine-watch-marks.json" if marks else None
        self.watch = self.make_watch()

    def make_watch(self) -> EngineWatch:
        watch = EngineWatch(engine=self.facade, clock=self.clock, bus=self.bus, notifier=self.notifier,
                            modelstate=self.modelstate, config_get=self.config.__getitem__, rules=self.rules,
                            marks_file=self.marks_file)
        self.facade.watch = watch
        self.writer.boot_guard = watch.boot_changed
        return watch

    async def begin(self) -> None:
        await self.modelstate.load()
        await self.writer.write_now()
        await self.watch.start()
        self.forget()

    async def restart_kernel(self) -> None:
        """内核重启：新的监视对象（内存里的水位、去重表都是空的），水位文件留着。"""
        await self.watch.stop()
        self.watch = self.make_watch()
        await self.watch.start()

    def forget(self) -> None:
        self.notifier.alerts.clear()

    async def tick(self, advance_ms: int = 10_000) -> None:
        self.clock.advance(advance_ms)
        for kit in (self.engine, *self.others):
            kit.heartbeat(self.clock.now_ms())
        await self.watch.tick()

    def event(self, reason: str, symbol: str | None = "EUL/USDT", detail: str | None = None, *,
              ts_ms: int | None = None, cycle_id: int | None = None, kit: EngineLedgerKit | None = None) -> int:
        return (kit or self.engine).add_gate_event(reason=reason, symbol=symbol, detail=detail,
                                                   ts_ms=self.clock.now_ms() if ts_ms is None else ts_ms,
                                                   cycle_id=cycle_id)

    def alerts(self, kind: str | None = None) -> list[dict]:
        return [a for a in self.notifier.alerts if kind is None or a["kind"] == kind]

    def trading(self) -> list[dict]:
        """交易层告警（engine_、kernel_rules_stale 开头的，去掉链路、重启、帧那几种已有的）。"""
        existing = {"engine_connected", "engine_lost", "engine_ledger_unavailable", "engine_restarted",
                    "engine_model_mismatch", "engine_selfcheck_failed", "engine_not_armed", "engine_late_ack"}
        return [a for a in self.notifier.alerts if a["kind"] not in existing and not a["kind"].startswith("bridge_")]

    def switch_to(self, mode: str, *, boot_id: str, started_ms: int) -> EngineLedgerKit:
        """指向文件换成另一本账本（演练 → 真实，或反过来）。"""
        kit = make_engine(self.bridge_dir, mode=mode, boot_id=boot_id, started_ms=started_ms,
                          heartbeat_ms=self.clock.now_ms())
        self.others.append(kit)
        return kit

    def close(self) -> None:
        for kit in (self.engine, *self.others):
            kit.close()


@pytest.fixture
def make_world(tmp_path):
    made: list[World] = []
    opened = []

    def build(**kwargs: Any) -> World:
        context = temp_ledger(tmp_path / f"kernel{len(made)}", ManualClock(NOW))
        ledger = context.__enter__()
        opened.append(context)
        world = World(tmp_path / f"w{len(made)}", ledger, **kwargs)
        made.append(world)
        return world

    yield build
    for world in made:
        world.close()
    for context in opened:
        context.__exit__(None, None, None)


# ====================================================================== ① 闸门事件逐行


ROWS = [
    ("open_outcome_unknown", "cid=c1 exc=RequestTimeout code=- verify=read_failed filled=- status=-", None,
     "engine_open_outcome_unknown", CRIT, "open_outcome_unknown:EULUSDT:c1", "开仓请求结果不明，交易所核实：read_failed"),
    ("open_outcome_unknown", "cid=c9 exc=RequestTimeout code=- verify=not_filled filled=0 status=EXPIRED", None,
     "engine_open_outcome_unknown", INFO, "open_outcome_unknown:EULUSDT:c9", "not_filled"),
    ("fill_mismatch", "cid=c2 req=10 trunc=10 filled=7 status=FILLED step=1", None,
     "engine_fill_mismatch", CRIT, "fill_mismatch:EULUSDT:c2", "开仓成交数量与申请不符，已暂停该币新开"),
    ("stop_missing", "side=long stop_id=7001 stop_price=1.4 exch_contracts=10", None,
     "engine_stop_missing", CRIT, "stop_missing:EULUSDT:long:7001", "的止损单在交易所上找不到"),
    ("stop_missing", "side=long stop_id=7002 stop_price=1.4 exch_contracts=10 mapping=unverified", None,
     "engine_stop_missing", WARN, "stop_missing:EULUSDT:long:7002:unverified", "止损单号对应关系还没核实"),
    ("foreign_order", "kind=normal id=55 client_id=web_1 side=BUY position_side=LONG type=LIMIT reduce_only=False "
     "close_position=- qty=3 trigger=- notional_est=4.5", None,
     "engine_foreign_order", CRIT, "foreign_order:55", "EULUSDT LIMIT BUY；已暂停该币新开（系统不会自动撤单）"),
    ("foreign_order", "kind=algo id=56 client_id=- side=SELL position_side=LONG type=STOP_MARKET reduce_only=- "
     "close_position=True qty=- trigger=1.2 notional_est=- mapping=unverified", None,
     "engine_foreign_order", WARN, "foreign_order:56:unverified", "这一条只记录、没有暂停该币"),
    ("algo_id_mapping_suspect", "missing=2 algo_count=0 sample=EUL/USDT:long:7001", None,
     "engine_algo_id_mapping_suspect", CRIT, "algo_id_mapping_suspect:boot-a", "（2 条）"),
    ("stale_stop_pending", "side=long id=6 trigger=1.3", None,
     "engine_stale_stop_pending", WARN, "stale_stop_pending:EULUSDT:6", "旧止损单仍挂在交易所上（6）"),
    ("qty_mismatch", "side=short engine=10 engine_trunc=10 exchange=8 step=1 step_prev=-", None,
     "engine_qty_mismatch", CRIT, "qty_mismatch:EULUSDT:short", "引擎记录的数量与交易所不一致，已暂停该币新开"),
    ("positions_read_failed", "NetworkError no_snapshot", None,
     "engine_positions_read_failed", CRIT, "positions_read_failed:EULUSDT", "读持仓失败且没有本轮快照"),
    ("liq_before_stop", "side=long liq=1.0 stop=0.9", None,
     "engine_liq_before_stop", CRIT, "liq_before_stop:EULUSDT:long", "强平价在止损价之前"),
    ("unrecorded_exit", "side=long amount=10 exit_price=- source=none", None,
     "engine_unrecorded_exit", CRIT, "unrecorded_exit:EULUSDT:long", "已补记一笔（估算）"),
    ("position_mode_mismatch", "category=open cid=-", None,
     "engine_position_mode_mismatch", CRIT, "position_mode_mismatch", "持仓方向与账户设置不符"),
    ("positions_from_snapshot", "fetch_positions fallback:ExchangeNotAvailable", 41,
     "engine_positions_from_snapshot", WARN, "positions_from_snapshot:41", "改用轮前快照回答"),
    ("exchange_rule", "rule=min_notional need=20 got=10 price=100 qty_req=0.1 qty_trunc=0.1 notional=10", None,
     "engine_exchange_rule", WARN, f"exchange_rule:EULUSDT:{DAY}", "不会提高金额"),
    ("data_stale", "tf=30m lag_min=95 limit_min=30", None,
     "engine_data_stale", WARN, f"data_stale:EULUSDT:{DAY}", "本轮 K 线过期"),
    ("leverage_mismatch", "leverage=20 max=10 margin_mode=- expect_margin=- multi_assets=- expect_multi=- status=ok",
     None, "engine_leverage_mismatch", WARN, f"leverage_mismatch:EULUSDT:{DAY}", "不符合期望值或读不到"),
    ("margin_insufficient", "need=5 available=1 approved_margin=0 leverage=10", 41,
     "engine_margin_insufficient", WARN, "margin:41", "可用保证金不足"),
    ("margin_halt", "symbol=EUL/USDT cid=c3 code=-2019", 42,
     "engine_margin_insufficient", WARN, "margin:42", "本轮停止新开仓"),
    ("guard_error", "RuntimeError: boom", 41,
     "engine_guard_error", WARN, f"guard_error:{HOUR}", "系统保护检查出错"),
    ("held_no_market", "EUL/USDT", None,
     "engine_held_no_market", WARN, f"held_no_market:EULUSDT:{DAY}", "持仓照常由原策略管理"),
    ("open_orders_read_failed", "algo NetworkError", None,
     "engine_read_failed", WARN, f"read_failed:open_orders_read_failed:{HOUR}", "（NetworkError）"),
    ("account_config_read_failed", "ExchangeError", None,
     "engine_read_failed", WARN, f"read_failed:account_config_read_failed:{HOUR}", "账户设置"),
    ("funding_read_failed", "NetworkError", None,
     "engine_read_failed", WARN, f"read_failed:funding_read_failed:{HOUR}", "资金费流水"),
    ("markets_refresh_failed", "rate_limited last_ok_ms=1", None,
     "engine_read_failed", WARN, f"read_failed:markets_refresh_failed:{HOUR}", "市场信息"),
    ("open_hold_cleared", "reason=qty_mismatch by=auto:clean_cycles after_cycles=2 operator=-", None,
     "engine_open_hold_cleared", INFO, None, "的暂停已解除（auto:clean_cycles）"),
]


NO_SYMBOL_TEXT = ("algo_id_mapping_suspect", "position_mode_mismatch", "positions_from_snapshot", "margin_insufficient",
                  "margin_halt", "guard_error", "open_orders_read_failed", "account_config_read_failed",
                  "funding_read_failed", "markets_refresh_failed")

# §10 R-18 ②：约定键里没有任何唯一成分（UTC 日 / 小时、启动编号、轮次、单号、真实 cid、delivery_ms、trigger_ms）的行，
# 自有去重表与传给告警器的第二道键都加「#事件编号」。上表其余行的键里都有唯一成分，用约定键。另外两种也加：
# ``open_holds_unreadable``（下面单独的用例）、``cid=-`` 的 ``open_outcome_unknown``（R-13 的两例和 R-18 的补处理用例）。
EVENT_ID_REASONS = ("qty_mismatch", "positions_read_failed", "liq_before_stop", "unrecorded_exit",
                    "position_mode_mismatch")


@pytest.mark.parametrize("reason, detail, cycle, kind, level, key, fragment", ROWS,
                         ids=[f"{r[0]}-{i}" for i, r in enumerate(ROWS)])
async def test_each_gate_event_row_of_the_table(make_world, reason, detail, cycle, kind, level, key, fragment):
    world = make_world()
    await world.begin()
    event_id = world.event(reason, detail=detail, cycle_id=cycle)
    await world.tick()
    alerts = world.alerts(kind)
    assert len(alerts) == 1, world.notifier.alerts
    alert = alerts[0]
    own = None if key is None else (f"{key}#{event_id}" if reason in EVENT_ID_REASONS else key)   # §10 R-18 ②
    assert alert["level"] is level and alert["dedupe_key"] == (None if own is None else f"live:{own}")   # R-14、R-18 ①
    if own is not None:                                                  # 自有去重表里恰好是这一个键
        assert [k for k in world.watch._sent_keys if k.split("#")[0] == key] == [own]
    assert fragment in alert["message"]
    if reason not in NO_SYMBOL_TEXT:
        assert "EULUSDT" in alert["message"] and "EUL/USDT 开仓" not in alert["message"]   # 币种一律名单写法
    assert not alert["message"].startswith("演练：")
    if detail:
        assert f"（{detail}）" in alert["message"]                         # 明细原文放在文字末尾的括号里
    world.forget()
    await world.tick()                                                   # 水位已前进：不重报
    assert world.alerts(kind) == []


async def test_open_holds_unreadable_has_no_symbol_and_other_reasons_do_not_alert(make_world):
    world = make_world()
    await world.begin()
    unreadable = world.event("open_holds_unreadable", symbol=None, detail="raw_len=5")
    for reason in ("untracked_position", "open_hold", "gate_closed", "no_slot", "day_roll"):
        world.event(reason, detail="x")
    world.event("exchange_rule", "ZK/USDT", "rule=no_market need=- got=- price=- qty_req=1 qty_trunc=1 notional=10")
    await world.tick()
    assert [(a["kind"], a["level"], a["dedupe_key"]) for a in world.trading()] == [
        ("engine_open_holds_unreadable", CRIT, f"live:open_holds_unreadable#{unreadable}")]     # §10 R-18 ①


async def test_dry_ledger_alerts_are_at_most_warning_with_a_prefix_and_dry_texts_say_not_paused(make_world):
    world = make_world(mode="dry")
    await world.begin()
    world.event("fill_mismatch", detail="cid=c2 req=10 trunc=10 filled=7 status=FILLED step=1")
    world.event("foreign_order", detail="kind=normal id=55 side=BUY type=LIMIT")
    world.event("qty_mismatch", detail="side=long engine=10 exchange=8")
    world.event("exchange_rule", detail="rule=min_qty need=1 got=0.5")
    await world.tick()
    alerts = world.trading()
    assert [a["kind"] for a in alerts] == ["engine_fill_mismatch", "engine_foreign_order", "engine_qty_mismatch",
                                           "engine_exchange_rule"]
    assert all(a["level"] is WARN and a["message"].startswith("演练：") for a in alerts)
    assert "（演练不暂停）" in alerts[1]["message"] and "已暂停该币新开" not in alerts[1]["message"]
    assert "（演练不暂停）" in alerts[2]["message"] and "已暂停该币新开" not in alerts[2]["message"]
    # §10 R-16（K-C-4 第 (2) 条）：演练只把「已暂停该币新开」换成「（演练不暂停）」，「（系统不会自动撤单）」照留
    assert alerts[1]["message"].startswith(
        "演练：交易所上有一张不是引擎下的挂单：EULUSDT LIMIT BUY；（演练不暂停）（系统不会自动撤单）")


async def test_dry_foreign_order_with_an_unverified_mapping_uses_the_contract_sentence(make_world):
    """§10 R-16：演练且 ``mapping=unverified`` 时用约定那一句（只记录、没有暂停），不是「（演练不暂停）」。"""
    world = make_world(mode="dry")
    await world.begin()
    world.event("foreign_order", detail="kind=algo id=56 client_id=- side=SELL position_side=LONG type=STOP_MARKET "
                                        "mapping=unverified")
    await world.tick()
    alert = world.alerts("engine_foreign_order")[0]
    assert alert["level"] is WARN and alert["dedupe_key"] == "dry:foreign_order:56:unverified"
    assert alert["message"].startswith("演练：交易所上有一张不是引擎下的挂单：EULUSDT STOP_MARKET SELL；"
                                       "止损单号对应关系还没核实，这一条只记录、没有暂停该币")
    assert "（演练不暂停）" not in alert["message"]


async def test_a_backfilled_old_event_says_when_it_happened(make_world):
    world = make_world()
    await world.begin()
    world.event("stop_missing", detail="side=long stop_id=1 stop_price=1 exch_contracts=1",
                ts_ms=world.clock.now_ms() - 600_000)                    # 早于检查时刻 10 分钟
    world.event("data_stale", "ZK/USDT", "tf=30m lag_min=40 limit_min=30")
    await world.tick()
    old, new = world.alerts("engine_stop_missing")[0], world.alerts("engine_data_stale")[0]
    assert old["message"].endswith("（事件时间 UTC 2026-12-02 19:50，补发）")
    assert "补发" not in new["message"]


# ====================================================================== ② 下单记录


async def test_order_records(make_world):
    world = make_world()
    await world.begin()
    engine = world.engine
    engine.add_order(order_row_close("EUL/USDT", result="failed", error='binance {"code":-2022,"msg":"ReduceOnly"}'))
    engine.add_order(order_row_close("ZK/USDT", result="failed", error="NetworkError: timeout signature=abc"))
    engine.add_order(order_row_stop_place("TIA/USDT", result="failed", error="InvalidOrder: -2021"))
    engine.add_order(order_row_open("APR/USDT", result="failed", error='binance {"code": -1021, "msg":"ts"}'))
    engine.add_order(order_row_open("EUL/USDT", result="failed", error='binance {"code":-2019,"msg":"margin"}'))
    engine.add_order(order_row_open("OP/USDT", result="failed", error="InvalidOrder: -4164"))
    engine.add_order(order_row_open("ZK/USDT", result="ok"))
    await world.tick()
    got = [(a["kind"], a["level"], a["dedupe_key"]) for a in world.trading()]
    assert got == [("engine_close_rejected_reduceonly", WARN, f"live:close_rejected_reduceonly:EULUSDT:{DAY}"),
                   ("engine_close_failed", CRIT, f"live:engine_close_failed:ZKUSDT:{HOUR}"),
                   ("engine_stop_place_failed", CRIT, f"live:engine_stop_place_failed:TIAUSDT:{HOUR}"),
                   ("engine_clock_rejected", WARN, f"live:clock_rejected:{HOUR}"),
                   ("engine_open_rejected", WARN, f"live:open_rejected:OPUSDT:{DAY}")]
    close_failed = world.alerts("engine_close_failed")[0]["message"]
    assert close_failed.startswith("ZKUSDT 平仓单被拒：") and "signature=***" in close_failed and "abc" not in close_failed
    assert world.alerts("engine_stop_place_failed")[0]["message"].startswith("TIAUSDT 止损单被拒：")
    world.forget()
    engine.add_order(order_row_close("ZK/USDT", result="failed", error="again"))   # 同一小时：去重表挡住
    await world.tick()
    assert world.alerts("engine_close_failed") == []


async def test_dry_order_failures_are_warnings_with_the_prefix(make_world):
    world = make_world(mode="dry")
    await world.begin()
    world.engine.add_order(order_row_close("ZK/USDT", result="dry", error="NetworkError: x"))
    await world.tick()
    alert = world.alerts("engine_close_failed")[0]
    assert alert["level"] is WARN and alert["message"].startswith("演练：ZKUSDT 平仓单被拒")


# ====================================================================== ③ 状态类


def finish_cycle(world: World, note: str | None, *, trigger_ms: int | None = None) -> int:
    trigger = world.clock.now_ms() if trigger_ms is None else trigger_ms
    return world.engine.add_cycle(trigger_ms=trigger, note=note, mode="live")


async def test_a_problem_in_consecutive_cycles_alerts_once_at_the_threshold(make_world):
    world = make_world()
    await world.begin()
    finish_cycle(world, None)
    await world.tick()
    for note in ("account_unreachable", "account_unreachable", "account_unreachable"):
        finish_cycle(world, note)
        await world.tick()
    alerts = world.alerts("engine_cycle_problem")
    assert len(alerts) == 1 and alerts[0]["level"] is WARN and "account_unreachable" in alerts[0]["message"]
    finish_cycle(world, None)
    await world.tick()
    for note in ("rate_limited x", "rate_limited y"):
        finish_cycle(world, note)
        await world.tick()
    assert [a["message"] for a in world.alerts("engine_cycle_problem")][-1].count("rate_limited") == 1


async def test_symbols_with_errors_in_recent_cycles(make_world):
    world = make_world()
    await world.begin()
    for index in range(3):
        cycle = finish_cycle(world, None)
        world.engine.add_symbol_cycle(cycle, "EUL/USDT", action="error", error="boom")
        await world.tick()
    alerts = world.alerts("engine_symbol_errors")
    assert len(alerts) == 1 and alerts[0]["dedupe_key"] == f"live:symbol_errors:EULUSDT:{DAY}"


async def test_untracked_positions_in_consecutive_snapshots(make_world):
    world = make_world()
    await world.begin()
    for _ in range(3):
        world.engine.add_account_snapshot(ts_ms=world.clock.now_ms(), mode="live",
                                          untracked=[{"symbol": "TIA/USDT", "side": "long", "contracts": 1}])
        await world.tick()
    assert len(world.alerts("engine_untracked")) == 1


async def test_ledger_errors_growth(make_world):
    world = make_world()
    await world.begin()
    world.engine.set_state("ledger_errors", "2", updated_ms=world.clock.now_ms())
    await world.tick()
    world.engine.set_state("ledger_errors", "3", updated_ms=world.clock.now_ms())
    await world.tick()
    await world.tick()
    assert [a["message"] for a in world.alerts("engine_ledger_errors")] == ["引擎账本错误次数增加到 2（看引擎日志）",
                                                                          "引擎账本错误次数增加到 3（看引擎日志）"]


async def test_an_empty_valid_list_alerts_once_per_empty_window(make_world):
    world = make_world()
    await world.begin()
    world.writer._status.update(watchlist_valid=True, watchlist_members=0)
    await world.tick()
    await world.tick(179 * 60_000)
    assert world.alerts("engine_list_empty") == []
    await world.tick(2 * 60_000)
    await world.tick()
    assert len(world.alerts("engine_list_empty")) == 1
    world.writer._status.update(watchlist_members=3)
    await world.tick()
    world.writer._status.update(watchlist_members=0)
    await world.tick()
    await world.tick(181 * 60_000)
    assert len(world.alerts("engine_list_empty")) == 2


async def test_stale_contract_rules_alert_hourly(make_world):
    world = make_world()
    world.rules.refreshed_ms = None
    await world.begin()
    await world.tick()
    assert world.alerts("kernel_rules_stale") == []                      # begin() 里那一次已经发过（被清掉了）
    world.rules.refreshed_ms = world.clock.now_ms()
    await world.tick(3 * 3_600_000 + 1000)
    alerts = world.alerts("kernel_rules_stale")
    assert len(alerts) == 1 and alerts[0]["dedupe_key"].startswith("live:rules_stale:")
    await world.tick(60_000)
    assert len(world.alerts("kernel_rules_stale")) == 1                  # 同一小时只一条


async def test_an_overdue_cycle_alerts_once_per_trigger(make_world):
    world = make_world()
    await world.begin()
    trigger = world.clock.now_ms()
    finish_cycle(world, None, trigger_ms=trigger)
    await world.tick(HALF_HOUR_MS + 60_000)
    assert world.alerts("engine_cycle_overdue") == []
    await world.tick(70_000)
    await world.tick()
    alerts = world.alerts("engine_cycle_overdue")
    assert len(alerts) == 1 and alerts[0]["dedupe_key"] == f"live:cycle_overdue:{trigger}"


async def test_a_held_symbol_with_a_scheduled_delivery(make_world):
    world = make_world()
    world.rules.by_symbol = {"EULUSDT": instrument("EULUSDT", 1_798_000_000_000),
                             "ZKUSDT": instrument("ZKUSDT", 4_133_404_800_000)}
    world.engine.add_position("EUL/USDT", "long")
    world.engine.add_position("ZK/USDT", "short")
    await world.begin()
    await world.tick()
    assert world.alerts("engine_held_delivery_scheduled") == []        # 启动时那一条已发过（begin 里清掉了），本进程不重发
    await world.restart_kernel()                                         # 内核重启：去重表是空的，再发一次
    alerts = world.alerts("engine_held_delivery_scheduled")
    assert len(alerts) == 1 and alerts[0]["dedupe_key"] == "live:held_delivery:EULUSDT:1798000000000"
    assert "持仓不会被系统平掉" in alerts[0]["message"]


async def test_backfill_backlog_on_a_live_ledger(make_world):
    world = make_world()
    await world.begin()
    world.engine.set_state("backfill_pending", json.dumps({"EUL/USDT": world.clock.now_ms()}),
                           updated_ms=world.clock.now_ms())
    await world.tick(4 * HALF_HOUR_MS - 20_000)
    assert world.alerts("engine_backfill_pending") == []
    await world.tick(30_000)
    alerts = world.alerts("engine_backfill_pending")
    assert len(alerts) == 1 and alerts[0]["dedupe_key"].startswith("live:backfill_pending:")


async def test_ledger_migration_failure_needs_the_rewrite_after_the_pointer(make_world):
    world = make_world()
    t0 = world.clock.now_ms()
    world.engine.set_state("ledger_ext_error", "OperationalError: database is locked", updated_ms=t0)   # T0：构造账本时
    world.clock.advance(1000)
    t1 = world.clock.now_ms()
    world.engine.start(boot_id="boot-m", mode="live", started_ms=t1, heartbeat_ms=t1)                                # T1：写指向文件
    write_pointer(world.bridge_dir, mode="live", boot_id="boot-m", started_ms=t1)
    await world.modelstate.load()
    await world.watch.start()
    await world.tick()
    assert world.alerts("engine_ledger_migration_failed") == []          # 只有 T0 那一次：不报（这就是为什么要重写）
    world.engine.set_state("ledger_ext_error", "OperationalError: database is locked",
                           updated_ms=world.clock.now_ms())              # T2 ≥ T1：E2-11 的重写
    await world.tick()
    alerts = world.alerts("engine_ledger_migration_failed")
    assert len(alerts) == 1 and alerts[0]["level"] is WARN
    assert alerts[0]["dedupe_key"] == "live:ledger_migration_failed:boot-m"
    for _ in range(12):
        await world.tick(100_000)                                         # 条件持续 20 分钟
    assert len(world.alerts("engine_ledger_migration_failed")) == 1


async def test_open_holds_present_at_kernel_start(make_world):
    world = make_world()
    world.engine.set_state("capabilities", CAPS, updated_ms=T0 + 1)
    world.engine.set_state("open_holds", json.dumps({"EUL/USDT": {"since_ms": T0, "items": [
        {"reason": "qty_mismatch", "since_ms": T0, "detail": "x", "cid": None}]}}), updated_ms=T0 + 1)
    await world.modelstate.load()
    await world.watch.start()
    alerts = world.alerts("engine_open_holds_present")
    assert len(alerts) == 1 and alerts[0]["message"] == "内核启动时，引擎暂停表里已有 1 个币：EULUSDT"
    await world.tick()
    assert len(world.alerts("engine_open_holds_present")) == 1


# ====================================================================== 映射核实前后、系统性 guard_error、去重表


async def test_unverified_then_verified_stop_missing_both_alert(make_world):
    world = make_world()
    await world.begin()
    world.event("stop_missing", detail="side=long stop_id=7001 stop_price=1.4 exch_contracts=10 mapping=unverified")
    world.event("algo_id_mapping_suspect", symbol=None, detail="missing=1 algo_count=0 sample=EUL/USDT:long:7001")
    await world.tick()
    await world.tick(30 * 60_000)
    world.event("stop_missing", detail="side=long stop_id=7001 stop_price=1.4 exch_contracts=10")
    await world.tick()
    alerts = world.alerts("engine_stop_missing")
    assert [(a["level"], a["dedupe_key"]) for a in alerts] == [
        (WARN, "live:stop_missing:EULUSDT:long:7001:unverified"), (CRIT, "live:stop_missing:EULUSDT:long:7001")]
    assert world.alerts("engine_algo_id_mapping_suspect")[0]["level"] is CRIT


async def test_systemic_guard_errors_accumulate_across_checks(make_world):
    world = make_world()
    await world.begin()
    world.event("guard_error", "A/USDT", "RuntimeError: x", cycle_id=10)
    world.event("guard_error", "B/USDT", "RuntimeError: x", cycle_id=10)
    await world.tick()
    assert world.alerts("engine_guard_error_systemic") == []
    world.event("guard_error", "C/USDT", "RuntimeError: x", cycle_id=10)   # 同一轮的第 3 个币分在下一次检查里
    await world.tick()
    systemic = world.alerts("engine_guard_error_systemic")
    assert len(systemic) == 1 and systemic[0]["level"] is CRIT and "1 轮里 3 个币" in systemic[0]["message"]


async def test_systemic_guard_errors_in_two_adjacent_cycles_read_in_two_checks(make_world):
    world = make_world()
    await world.begin()
    world.event("guard_error", "A/USDT", "RuntimeError: x", cycle_id=20)
    await world.tick()
    await world.tick(HALF_HOUR_MS)
    world.event("guard_error", "B/USDT", "RuntimeError: x", cycle_id=21)
    await world.tick()
    systemic = world.alerts("engine_guard_error_systemic")
    assert len(systemic) == 1 and "2 轮里 2 个币" in systemic[0]["message"]


async def test_two_non_adjacent_cycles_do_not_count_and_a_ledger_switch_clears_the_tally(make_world):
    world = make_world(mode="dry")
    await world.begin()
    world.event("guard_error", "A/USDT", "x", cycle_id=30)
    await world.tick()
    world.event("guard_error", "B/USDT", "x", cycle_id=32)
    await world.tick()
    assert world.alerts("engine_guard_error_systemic") == []
    world.event("guard_error", "C/USDT", "x", cycle_id=33)
    await world.tick()
    assert len(world.alerts("engine_guard_error_systemic")) == 1          # 32、33 相邻
    world.forget()
    live = world.switch_to("live", boot_id="boot-l", started_ms=world.clock.now_ms())
    await world.tick()
    assert world.watch._guard_errors == {}
    world.event("guard_error", "D/USDT", "x", cycle_id=34, kit=live)
    await world.tick()
    assert world.alerts("engine_guard_error_systemic") == []             # 换账本后累计从零开始


async def test_own_dedupe_table_by_utc_day_and_cleared_on_a_ledger_switch(make_world):
    """D-I-6 自有去重表按 UTC 日、换账本时清空；K 层修复第 1 轮起告警器是带 300 秒去重的替身（§10 R-14）：演练账本
    刚发过同一个约定键，切到真实后 300 秒内的第一条照样记下——传给告警器的键前面带了账本模式。"""
    world = make_world(mode="dry", notifier_dedupe_s=300)
    await world.begin()
    world.clock.set(T0 + 3 * 3_600_000)                                  # 23:00 UTC
    world.event("exchange_rule", detail="rule=min_notional need=20")
    await world.tick()
    await world.tick(30 * 60_000)                                        # 23:30：同一个 UTC 日
    world.event("exchange_rule", detail="rule=min_notional need=20")
    await world.tick()
    assert len(world.alerts("engine_exchange_rule")) == 1
    await world.tick(40 * 60_000)                                        # 00:10 第二天
    world.event("exchange_rule", detail="rule=min_notional need=20")
    await world.tick()
    keys = [a["dedupe_key"] for a in world.alerts("engine_exchange_rule")]
    assert keys == ["dry:exchange_rule:EULUSDT:2026-12-02", "dry:exchange_rule:EULUSDT:2026-12-03"]
    live = world.switch_to("live", boot_id="boot-l", started_ms=world.clock.now_ms() - 1000)
    world.event("exchange_rule", detail="rule=min_notional need=20", kit=live)
    await world.tick()
    alerts = world.alerts("engine_exchange_rule")
    assert len(alerts) == 3 and not alerts[-1]["message"].startswith("演练：")     # 换账本：去重表清空，真实级别
    assert alerts[-1]["dedupe_key"] == "live:exchange_rule:EULUSDT:2026-12-03"
    sent = world.notifier.last
    gap = sent["live:exchange_rule:EULUSDT:2026-12-03"] - sent["dry:exchange_rule:EULUSDT:2026-12-03"]
    assert 0 < gap < 300_000                                             # 确实在 300 秒窗口里：不带前缀就会被丢掉
    assert [a for a in world.notifier.dropped if a["kind"] == "engine_exchange_rule"] == []


async def test_systemic_guard_errors_are_not_resent_once_the_condition_is_over(make_world):
    """K-C-2：轮次 10 有 3 个币 guard_error → 一条；推进 1 小时、之后只有别的事件（轮次 12 的 exchange_rule、轮次 14 的
    data_stale）→ 不再发。之后真的又出现相邻两轮都有 guard_error → 照样发。"""
    world = make_world()
    await world.begin()
    for symbol in ("A/USDT", "B/USDT", "C/USDT"):
        world.event("guard_error", symbol, "RuntimeError: x", cycle_id=10)
    await world.tick()
    assert len(world.alerts("engine_guard_error_systemic")) == 1
    await world.tick(3_600_000)                                          # 推进 1 小时：新的 UTC 小时
    world.event("exchange_rule", "ZK/USDT", "rule=min_notional need=20", cycle_id=12)
    await world.tick()
    assert len(world.alerts("engine_exchange_rule")) == 1                # 这一页确实读到、处理了
    assert len(world.alerts("engine_guard_error_systemic")) == 1         # 不再发
    await world.tick(3_600_000)
    world.event("data_stale", "ZK/USDT", "tf=30m lag_min=95 limit_min=30", cycle_id=14)
    await world.tick()
    assert len(world.alerts("engine_guard_error_systemic")) == 1
    world.event("guard_error", "D/USDT", "RuntimeError: y", cycle_id=15)
    await world.tick()
    assert len(world.alerts("engine_guard_error_systemic")) == 1         # 轮次 15 只有 1 个币、14 没有
    world.event("guard_error", "E/USDT", "RuntimeError: y", cycle_id=16)
    await world.tick()
    systemic = world.alerts("engine_guard_error_systemic")
    assert len(systemic) == 2 and "2 轮里 2 个币" in systemic[1]["message"]   # 15、16 相邻：新的条件照样发


async def test_the_same_symbol_and_side_qty_mismatch_a_day_apart_alerts_twice(make_world):
    """§10 R-13：键里没有唯一成分的行（``qty_mismatch:{币}:{方向}``），自有表按「约定键#事件编号」：同币同方向相隔 1 天的
    第二次 CRITICAL 照样发出。告警器是带 300 秒去重的替身；第二道键按 R-18 ① 也带事件编号（加模式前缀）。"""
    world = make_world(notifier_dedupe_s=300)
    await world.begin()
    first = world.event("qty_mismatch", detail="side=long engine=10 engine_trunc=10 exchange=8 step=1 step_prev=-")
    await world.tick()
    await world.tick(86_400_000)                                         # 1 天以后，同一个内核进程
    second = world.event("qty_mismatch", detail="side=long engine=12 engine_trunc=12 exchange=9 step=1 step_prev=-")
    await world.tick()
    alerts = world.alerts("engine_qty_mismatch")
    assert [(a["level"], a["dedupe_key"]) for a in alerts] == [
        (CRIT, f"live:qty_mismatch:EULUSDT:long#{first}"), (CRIT, f"live:qty_mismatch:EULUSDT:long#{second}")]
    assert "exchange=8" in alerts[0]["message"] and "exchange=9" in alerts[1]["message"]
    assert world.notifier.dropped == []
    own = world.watch._sent_keys
    assert f"qty_mismatch:EULUSDT:long#{first}" in own and f"qty_mismatch:EULUSDT:long#{second}" in own
    assert "qty_mismatch:EULUSDT:long" not in own


async def test_open_outcome_unknown_without_a_cid_not_filled_then_read_failed_is_critical_and_sent(make_world):
    """§10 R-13：``cid=-`` 的结果不明开仓，先 ``not_filled``（INFO）后 ``read_failed``：第二条是 CRITICAL 且发出，
    不被第一条（同一个约定键）挡住。"""
    world = make_world(notifier_dedupe_s=300)
    await world.begin()
    first = world.event("open_outcome_unknown",
                        detail="cid=- exc=RequestTimeout code=- verify=not_filled filled=0 status=EXPIRED")
    await world.tick()
    await world.tick(HALF_HOUR_MS)                                       # 下一轮
    second = world.event("open_outcome_unknown",
                         detail="cid=- exc=RequestTimeout code=- verify=read_failed filled=- status=-")
    await world.tick()
    alerts = world.alerts("engine_open_outcome_unknown")
    assert [(a["level"], a["dedupe_key"]) for a in alerts] == [                       # 第二道键带事件编号（R-18 ①）
        (INFO, f"live:open_outcome_unknown:EULUSDT:-#{first}"), (CRIT, f"live:open_outcome_unknown:EULUSDT:-#{second}")]
    assert "交易所核实：read_failed。该币已暂停新开" in alerts[1]["message"]
    assert world.notifier.dropped == []


SAME_KEY_PAIRS = [
    pytest.param("open_outcome_unknown", "open_outcome_unknown:EULUSDT:-",
                 ("cid=- exc=RequestTimeout code=- verify=not_filled filled=0 status=EXPIRED",
                  "cid=- exc=RequestTimeout code=- verify=read_failed filled=- status=-"),
                 (INFO, CRIT), id="open_outcome_unknown-cid-dash-not_filled-then-read_failed"),
    pytest.param("qty_mismatch", "qty_mismatch:EULUSDT:long",
                 ("side=long engine=10 engine_trunc=10 exchange=8 step=1 step_prev=-",
                  "side=long engine=12 engine_trunc=12 exchange=9 step=1 step_prev=-"),
                 (CRIT, CRIT), id="qty_mismatch-same-symbol-and-side-twice"),
]


@pytest.mark.parametrize("reason, key, details, levels", SAME_KEY_PAIRS)
async def test_two_events_with_the_same_key_backfilled_in_one_check_are_both_recorded(make_world, reason, key,
                                                                                      details, levels):
    """§10 R-18 ①：内核停着期间，引擎写了同一个约定键的两条不同事件（相隔 30 分钟）；内核重启后从水位文件接着读，两条在
    **同一次检查**里补处理。告警器是带 300 秒去重的替身（按它自己的时钟，两条在它看来是同一时刻）：第二道键带事件编号，
    两条都记下、一条都没丢（K 第 1 轮之后第二道键只是「模式:约定键」，第二条会被丢掉、也不进告警账本）。"""
    world = make_world(notifier_dedupe_s=300)
    await world.begin()
    await world.tick()
    assert world.marks_file.exists()
    await world.watch.stop()                                             # 内核停机
    world.forget()
    down = world.clock.now_ms()
    first = world.event(reason, detail=details[0], ts_ms=down + 60_000)
    second = world.event(reason, detail=details[1], ts_ms=down + 60_000 + HALF_HOUR_MS)
    world.clock.advance(HALF_HOUR_MS + 10 * 60_000)
    world.watch = world.make_watch()
    await world.watch.start()                                            # 第一次检查：从水位文件接着读，两条一起补处理
    alerts = world.alerts(f"engine_{reason}")
    assert [(a["level"], a["dedupe_key"]) for a in alerts] == [(levels[0], f"live:{key}#{first}"),
                                                               (levels[1], f"live:{key}#{second}")]
    assert world.notifier.dropped == []
    assert all("补发）" in a["message"] for a in alerts)                   # 两条都是补处理的旧事件
    await world.tick()
    assert len(world.alerts(f"engine_{reason}")) == 2                    # 水位已前进：不重报


async def test_two_margin_events_in_the_same_cycle_alert_once(make_world):
    """§10 R-18 ②：``margin:{轮次}`` 键里带轮次，恢复为约定键（每轮一条）。同一轮的保证金事件（同一次检查里一条
    ``margin_insufficient``、一条 ``margin_halt``，10 分钟后又一条）只告警一次——挡住后两条的是自有去重表（第三条与第一条
    相隔超过 300 秒，告警器的去重挡不住）；下一轮再告警一次。"""
    world = make_world(notifier_dedupe_s=300)
    await world.begin()
    world.event("margin_insufficient", "A/USDT", "need=5 available=1 approved_margin=0 leverage=10", cycle_id=41)
    world.event("margin_halt", "B/USDT", "symbol=B/USDT cid=c3 code=-2019", cycle_id=41)
    await world.tick()
    await world.tick(10 * 60_000)
    world.event("margin_insufficient", "C/USDT", "need=5 available=0.5 approved_margin=5 leverage=10", cycle_id=41)
    await world.tick()
    assert [a["dedupe_key"] for a in world.alerts("engine_margin_insufficient")] == ["live:margin:41"]
    assert world.notifier.dropped == []                                  # 是自有表挡住的，不是告警器
    assert [k for k in world.watch._sent_keys if k.startswith("margin:")] == ["margin:41"]
    await world.tick(HALF_HOUR_MS)
    world.event("margin_insufficient", "A/USDT", "need=5 available=1 approved_margin=0 leverage=10", cycle_id=42)
    await world.tick()
    assert [a["dedupe_key"] for a in world.alerts("engine_margin_insufficient")] == ["live:margin:41", "live:margin:42"]


async def test_a_unique_part_written_as_a_dash_counts_as_none(make_world):
    """§10 R-18 ② 的解读（报告里写明）：键里的唯一成分取不到、写成 ``-`` 时（没有轮次号的保证金事件 ``margin:-``），与
    ``cid=-`` 同样按没有唯一成分处理、加事件编号：同一次检查里两条都告警，不会一条挡住此后 7 天的同类告警。"""
    world = make_world(notifier_dedupe_s=300)
    await world.begin()
    first = world.event("margin_halt", "A/USDT", "symbol=A/USDT cid=c3 code=-2019")
    second = world.event("margin_halt", "B/USDT", "symbol=B/USDT cid=c4 code=-2019")
    await world.tick()
    assert [a["dedupe_key"] for a in world.alerts("engine_margin_insufficient")] == [
        f"live:margin:-#{first}", f"live:margin:-#{second}"]
    assert world.notifier.dropped == []


async def test_startup_summaries_wait_until_the_engine_state_can_be_trusted(make_world):
    """K-S-5：内核第一次读到账本时，引擎还没重写能力标记（暂停表、止损缺失都还是上一个进程写的 → null）：不发，也不当成
    「发过了」；引擎重写之后的那一次检查各发一次，之后不再发。演练账本、没有水位文件（只记水位 + 摘要）。"""
    world = make_world(mode="dry")
    holds = json.dumps({"EUL/USDT": {"since_ms": T0, "items": [
        {"reason": "qty_mismatch", "since_ms": T0, "detail": "x", "cid": None}]}})
    missing = json.dumps([{"symbol": "ZK/USDT", "side": "short", "stop_order_id": "7002", "stop_price": 1.4,
                           "exchange_contracts": 3, "since_ms": T0, "mapping": "verified"}])
    world.engine.set_states({"capabilities": CAPS, "open_holds": holds, "stop_missing": missing},
                            updated_ms=T0 - 1)                           # 指向文件 started_ms = T0：上一个进程写的
    await world.modelstate.load()
    await world.watch.start()
    await world.tick()
    assert world.alerts("engine_open_holds_present") == [] and world.alerts("engine_stop_missing") == []
    world.engine.set_states({"capabilities": CAPS, "open_holds": holds, "stop_missing": missing},
                            updated_ms=world.clock.now_ms())             # 本进程重写
    await world.tick()
    present = world.alerts("engine_open_holds_present")
    assert len(present) == 1 and present[0]["message"] == "演练：内核启动时，引擎暂停表里已有 1 个币：EULUSDT"
    stops = world.alerts("engine_stop_missing")
    assert len(stops) == 1 and stops[0]["level"] is WARN
    assert stops[0]["dedupe_key"] == "dry:stop_missing:ZKUSDT:short:7002"
    await world.tick()
    assert len(world.alerts("engine_open_holds_present")) == 1 and len(world.alerts("engine_stop_missing")) == 1


async def test_the_symbol_errors_read_is_bound_to_the_snapshot_ledger(make_world):
    """K-S-6：状态类告警里 ``symbol_errors_recent`` 也带 ``expect``；快照之后引擎恰好换了账本 → ``pointer_mismatch``，
    走现成的跳过分支（不抛出、不告警）。"""
    world = make_world()
    await world.begin()
    finish_cycle(world, None)
    await world.tick()                                                   # 第一次只记轮次基线
    seen: list = []
    raised: list = []
    original = world.facade.read

    async def read(method: str, *args: Any, **kwargs: Any) -> Any:
        if method == "symbol_errors_recent":
            seen.append(kwargs.get("expect"))
            if len(seen) == 2:
                world.switch_to("dry", boot_id="boot-dry", started_ms=world.clock.now_ms())
        try:
            return await original(method, *args, **kwargs)
        except watch_module.EngineLedgerUnavailable as exc:
            raised.append((method, exc.reason))
            raise

    world.facade.read = read
    for _ in range(2):
        cycle = finish_cycle(world, None)
        world.engine.add_symbol_cycle(cycle, "EUL/USDT", action="error", error="boom")
        await world.tick()
    assert seen == [("live", "engine.sqlite", "boot-a")] * 2
    assert raised == [("symbol_errors_recent", "pointer_mismatch")]
    assert world.alerts("engine_symbol_errors") == []


async def test_the_api_key_header_is_redacted_in_alert_texts(make_world):
    """K-S-7（§10 R-16）：告警文字里的 ``X-MBX-APIKEY`` 请求头写法和引擎 ``redact.py`` 一样打码。"""
    world = make_world()
    await world.begin()
    world.event("positions_read_failed", detail="NetworkError headers={'X-MBX-APIKEY': 'abcDEF123456'} no_snapshot")
    world.engine.add_order(order_row_close("ZK/USDT", result="failed",
                                           error="NetworkError X-MBX-APIKEY: abcDEF123456 signature=deadbeef"))
    await world.tick()
    gate = world.alerts("engine_positions_read_failed")[0]["message"]
    order = world.alerts("engine_close_failed")[0]["message"]
    assert all("abcDEF123456" not in text and "deadbeef" not in text for text in (gate, order))
    assert "'X-MBX-APIKEY': '***'" in gate and "X-MBX-APIKEY: ***" in order and "signature=***" in order


# ====================================================================== ⓪ 水位与账本身份


async def test_switching_from_dry_to_a_new_live_ledger_backfills_from_its_start(make_world):
    world = make_world(mode="dry")
    for _ in range(63):
        world.event("gate_closed", detail="x", ts_ms=T0 - 10)
    world.engine.begin()
    for index in range(1451):
        world.engine.conn.execute("INSERT INTO order_event(ts_ms, category, result) VALUES(?, 'open', 'dry')",
                                  (T0 - 10,))
    world.engine.commit()
    await world.begin()
    assert world.watch._alert_marks == {"gate_event_id": 63, "order_event_id": 1451}
    world.clock.advance(1000)
    started = world.clock.now_ms()
    live = world.switch_to("live", boot_id="boot-live", started_ms=started)
    world.event("open_holds_unreadable", symbol=None, detail="raw_len=3", ts_ms=started + 10, kit=live)
    world.event("qty_mismatch", detail="side=long engine=1 exchange=2", ts_ms=started + 20, kit=live)
    live.add_order(order_row_close("EUL/USDT", ts_ms=started + 30, result="failed", error="NetworkError"))
    await world.tick()
    kinds = [(a["kind"], a["level"]) for a in world.trading()]
    assert kinds == [("engine_open_holds_unreadable", CRIT), ("engine_qty_mismatch", CRIT),
                     ("engine_close_failed", CRIT)]                     # 真实级别、没有前缀
    assert world.watch._alert_ident == ("live", "engine.sqlite")
    assert world.watch._marks == {"finished_cycle_id": None, "account_snapshot_id": None, "order_event_id": None}
    saved = read_json(world.marks_file)
    assert (saved["mode"], saved["db_file"], saved["gate_event_id"], saved["order_event_id"]) == (
        "live", "engine.sqlite", 2, 1)
    assert stat.S_IMODE(os.stat(world.marks_file).st_mode) == 0o600


async def test_a_kernel_start_through_the_switch_branch_does_not_resend_the_oldest_orders_as_frames(make_world):
    """§10 R-15（K-C-3、K-S-4）：真实账本、没有水位文件 → 内核第一次读到账本走「换账本」分支；发帧水位里下单记录一项取
    告警补处理起点（引擎启动前 1 分钟之前的最大编号），其余两项是 None。下一次检查只为这之后的下单记录发订单帧，
    账本最早的旧下单记录不重发。"""
    world = make_world()                                                 # 指向文件 started_ms = T0
    for index in range(60):
        world.engine.add_order(order_row_open("EUL/USDT", ts_ms=T0 - 600_000 + index, client_order_id=f"old-{index}",
                                              result="ok", mode="live"))
    world.engine.add_order(order_row_open("ZK/USDT", ts_ms=T0 - 30_000, client_order_id="new-1", result="ok",
                                          mode="live"))
    world.engine.add_order(order_row_open("TIA/USDT", ts_ms=T0 + 1000, client_order_id="new-2", result="ok",
                                          mode="live"))
    published: list = []
    publish = world.bus.publish
    world.bus.publish = lambda event: (published.append(event), publish(event))[1]
    await world.modelstate.load()
    await world.watch.start()
    assert world.watch._alert_ident == ("live", "engine.sqlite")
    assert world.watch._marks == {"finished_cycle_id": None, "account_snapshot_id": None, "order_event_id": 60}
    await world.tick()
    assert [event.client_order_id for event in published if isinstance(event, OrderStateChanged)] == ["new-1", "new-2"]


async def test_kernel_restart_continues_from_the_marks_file(make_world):
    world = make_world()
    await world.begin()
    world.event("fill_mismatch", detail="cid=c1")
    await world.tick()
    assert len(world.alerts("engine_fill_mismatch")) == 1
    await world.watch.stop()
    world.forget()
    world.event("liq_before_stop", detail="side=long liq=1 stop=0.9")     # 内核停着期间引擎写的
    world.clock.advance(60_000)
    world.watch = world.make_watch()
    await world.watch.start()
    assert [a["kind"] for a in world.trading()] == ["engine_liq_before_stop"]  # 补发一次，旧的不重复
    await world.tick()
    assert [a["kind"] for a in world.trading()] == ["engine_liq_before_stop"]


async def test_without_a_marks_file_dry_only_records_and_summarises(make_world):
    world = make_world(mode="dry")
    world.event("qty_mismatch", detail="side=long")
    world.engine.set_state("capabilities", CAPS, updated_ms=T0 + 1)
    world.engine.set_state("stop_missing", json.dumps([
        {"symbol": "EUL/USDT", "side": "long", "stop_order_id": "7001", "stop_price": 1.4, "exchange_contracts": 10,
         "since_ms": T0, "mapping": "verified"}]), updated_ms=T0 + 1)
    await world.modelstate.load()
    await world.watch.start()
    assert world.alerts("engine_qty_mismatch") == []                     # 历史事件不补发
    summary = world.alerts("engine_stop_missing")
    assert len(summary) == 1 and summary[0]["dedupe_key"] == "dry:stop_missing:EULUSDT:long:7001"
    assert summary[0]["message"].startswith("演练：")


async def test_without_a_marks_file_a_live_pointer_backfills_from_the_engine_start(make_world):
    world = make_world()                                                 # 指向文件 started_ms = T0
    world.event("qty_mismatch", detail="side=long", ts_ms=T0 - 120_000)  # 启动前 2 分钟：不补
    world.event("fill_mismatch", detail="cid=c1", ts_ms=T0 - 30_000)     # 启动前 30 秒：补
    await world.modelstate.load()
    await world.watch.start()
    assert [a["kind"] for a in world.trading()] == ["engine_fill_mismatch"]


async def test_a_marks_file_of_another_ledger_is_a_ledger_switch_from_the_earlier_of_two_times(make_world):
    """D-S-7(a)：水位文件身份是演练；内核停着期间真实引擎启动过两次——第一次真实启动之后的 CRITICAL 也要补发。"""
    world = make_world(mode="live")
    saved_ms = T0 - 10 * 60_000
    world.marks_file.parent.mkdir(parents=True, exist_ok=True)
    write_json(world.marks_file, {"mode": "dry", "db_file": "engine_dry.sqlite", "boot_id": "old", "gate_event_id": 900,
                                  "order_event_id": 900, "saved_ms": saved_ms})
    world.event("open_outcome_unknown", detail="cid=c1 verify=open", ts_ms=saved_ms + 60_000)   # 第一次真实启动之后
    restart = T0 + 1000
    world.engine.start(boot_id="boot-2", mode="live", started_ms=restart, heartbeat_ms=restart)
    write_pointer(world.bridge_dir, mode="live", boot_id="boot-2", started_ms=restart)
    world.event("qty_mismatch", detail="side=long", ts_ms=restart + 10)
    world.clock.set(restart + 20_000)
    await world.modelstate.load()
    await world.watch.start()
    assert [a["kind"] for a in world.trading()] == ["engine_open_outcome_unknown", "engine_qty_mismatch"]


async def test_marks_above_the_ledger_maximum_are_a_ledger_switch(make_world):
    world = make_world()
    world.marks_file.parent.mkdir(parents=True, exist_ok=True)
    write_json(world.marks_file, {"mode": "live", "db_file": "engine.sqlite", "boot_id": "boot-a",
                                  "gate_event_id": 500, "order_event_id": 0, "saved_ms": T0 - 1})
    world.event("fill_mismatch", detail="cid=c1", ts_ms=T0 + 1)          # 账本是恢复的旧备份：最大编号只有 1
    await world.modelstate.load()
    await world.watch.start()
    assert [a["kind"] for a in world.trading()] == ["engine_fill_mismatch"]
    assert world.watch._alert_marks["gate_event_id"] == 1


async def test_twelve_hundred_events_are_paged_and_the_mark_only_moves_to_what_was_processed(make_world, monkeypatch):
    world = make_world()
    await world.begin()
    world.engine.begin()
    for index in range(1200):
        world.engine.conn.execute("INSERT INTO gate_event(ts_ms, cycle_id, reason, symbol, detail) "
                                  "VALUES(?, NULL, 'held_no_market', ?, NULL)", (NOW, f"S{index}/USDT"))
    world.engine.commit()
    monkeypatch.setattr(watch_module, "ALERT_MAX_PAGES", 2)
    await world.tick()
    assert world.watch._alert_marks["gate_event_id"] == 1000               # 两页：只到实际处理过的
    assert len(world.alerts("engine_held_no_market")) == 1000
    await world.tick()
    assert world.watch._alert_marks["gate_event_id"] == 1200 and len(world.alerts("engine_held_no_market")) == 1200


async def test_a_ledger_switch_between_snapshot_and_read_processes_nothing(make_world):
    world = make_world()
    await world.begin()
    world.event("fill_mismatch", detail="cid=c1")
    marks = dict(world.watch._alert_marks)
    original = world.facade.read
    switched: list[EngineLedgerKit] = []

    async def read(method: str, *args: Any, **kwargs: Any) -> Any:
        if method == "gate_events_after" and not switched:
            switched.append(world.switch_to("dry", boot_id="boot-dry", started_ms=world.clock.now_ms()))
        return await original(method, *args, **kwargs)

    world.facade.read = read
    await world.tick()
    assert world.trading() == [] and world.watch._alert_marks == marks     # 这一次整段不处理、水位不动
    world.facade.read = original
    switched[0].add_gate_event(reason="qty_mismatch", symbol="EUL/USDT", detail="side=long", ts_ms=world.clock.now_ms())
    await world.tick()
    alerts = world.trading()
    assert [a["kind"] for a in alerts] == ["engine_qty_mismatch"]          # 下一次按换账本处理：演练账本
    assert alerts[0]["level"] is WARN and alerts[0]["message"].startswith("演练：")
    assert world.watch._alert_ident == ("dry", "engine_dry.sqlite")


async def test_the_marks_file_waits_for_the_alerts_to_settle(make_world, monkeypatch):
    world = make_world()
    monkeypatch.setattr(watch_module, "MARKS_SETTLE_TIMEOUT_S", 0.05)
    await world.begin()                                                  # 第一次读到账本：从启动前 1 分钟补，写了文件
    first = read_json(world.marks_file)
    world.notifier.hang = True
    world.event("fill_mismatch", detail="cid=c1")
    await world.tick()
    assert world.alerts("engine_fill_mismatch") and world.watch._alert_marks["gate_event_id"] == 1
    assert read_json(world.marks_file) == first                          # 落账卡住：文件不前进（内存里前进了）
    world.notifier.hang = False
    await world.tick()
    saved = read_json(world.marks_file)
    assert saved["gate_event_id"] == 1 and saved["mode"] == "live" and saved["boot_id"] == "boot-a"
    assert set(saved) == {"mode", "db_file", "boot_id", "gate_event_id", "order_event_id", "saved_ms"}
    assert stat.S_IMODE(os.stat(world.marks_file).st_mode) == 0o600


async def test_a_notifier_without_settle_never_writes_the_marks_file(make_world):
    world = make_world()
    world.notifier.settle = None                                         # 某些替身没有 settle：按超时处理
    await world.begin()
    world.event("fill_mismatch", detail="cid=c1")
    await world.tick()
    assert world.alerts("engine_fill_mismatch") and not world.marks_file.exists()


async def test_no_marks_file_configured_means_no_persistence(make_world):
    world = make_world(marks=False)
    await world.begin()
    world.event("fill_mismatch", detail="cid=c1")
    await world.tick()
    assert world.alerts("engine_fill_mismatch") and world.notifier.settled == 0

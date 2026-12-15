"""引擎模式的只读接口：数据取自引擎账本（只读），接口路径和现有字段名不变。

装配是真的（``build_kernel(引擎模式的设置)`` 造出的应用），引擎一侧是 ``tmp_path`` 里的假账本和指向文件，名单是替身，
适配层不连任何东西，时钟是 ``ManualClock``。门面的快照缓存按注入的时钟算新旧：改了假账本之后要拨一下时钟（``World.tick``）。

三种链路状态：``ok``（心跳在 60 秒内）、``lost``（账本读得到、心跳过期：返回的是最后一次记录）、``missing``（账本读不到：
列表是空的，原因码在引擎注记里）。
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

import dmr_kernel.algo.dmr as algo_dmr
from dmr_kernel.api import routes_read
from dmr_kernel.bridge import position_id
from dmr_kernel.core.clock import ManualClock
from dmr_kernel.core.scheduler import EngineKernel, build_kernel
from dmr_kernel.core.types import Candle, PositionSide
from dmr_kernel.ledger import repo_candles
from dmr_kernel.listsync.sync import ListMember, ListView
from dmr_kernel.settings import load_settings
from tests.support.fake_adapter import FakeAdapter
from tests.unit.bridge.bridge_kit import (
    T0,
    EngineLedgerKit,
    make_engine,
    order_row_close,
    order_row_open,
    order_row_stop_cancel,
    order_row_stop_place,
    read_json,
)
from tests.unit.listsync.listsync_world import make_instrument

BASE = "/api/v1"
M30 = 1_800_000
H2 = 4 * M30
NOW = T0 + 60_000                    # 2026-12-02T20:01:00Z
TODAY, YESTERDAY = "2026-12-02", "2026-12-01"
SYMBOLS = ("EULUSDT", "ZKUSDT", "TIAUSDT", "APRUSDT", "OLDUSDT")

STATE_KEYS = ["env", "standin", "time_ms", "heartbeat_ms", "kernel_version", "model", "model3", "allowed", "button_meanings",
              "account", "counts", "list", "stream", "reconcile", "position_mode", "restrictions", "risk", "limits",
              "seat", "me"]
OPERATION_KEYS = ["switch", "switch_confirm", "switch_cancel", "start", "stop", "partial_close", "close_one",
                  "close_all", "abort", "takeover", "ignore", "restore", "cancel_takeover", "hand_stop_to_system"]
POSITION_KEYS = [
    "id", "symbol", "side", "generation", "status", "ownership", "is_mixed", "qty", "avg_price", "mark_price",
    "unrealized_pnl", "liquidation_price", "protection_state", "stop_price", "stop_note", "exit_ruleset",
    "signal_exit", "open_time_ms", "open_time_estimated", "exchange_qty", "consistent", "has_unconfirmed_orders",
    "closing", "pending_reason", "pending_flags", "origin_note", "leverage", "margin_mode", "has_stop_on_exchange",
    "version"]
TRADE_KEYS = [
    "id", "position_id", "symbol", "side", "ownership", "model", "is_mixed", "open_ms", "close_ms",
    "open_time_estimated", "max_qty", "open_avg", "close_avg", "open_notional", "gross_pnl", "fees", "funding",
    "net_pnl", "entry_reason", "exit_reason", "list_snapshot_id", "list_direction", "list_score", "duration_ms",
    "return_pct"]
TRADE_EXTRA_KEYS = ["pnl_is_estimate", "engine_exit_reason", "mode", "program"]
ORDER_KEYS = ["client_order_id", "intent_id", "purpose", "symbol", "side", "position_side", "kind", "order_type", "qty",
              "filled_qty", "avg_price", "trigger_price", "state", "raw_status", "sent_ms", "updated_ms"]
NOTE_KEYS = {"link", "mode", "as_of_ms", "reason"}
RISK_TRIPPED = ("account_tripped", "daily_loss_tripped", "drawdown_tripped", "model_tripped")
EFFECTIVE_KEYS = {"gate", "model", "trade_notional_usdt", "capital_usdt", "timeframe_short", "timeframe_long",
                  "max_symbols", "leverage_cap", "live_confirm", "long_program", "kernel_boot_id",
                  "trade_notional_by_symbol", "expected_leverage_max", "expected_margin_mode",   # 第二阶段 §2.1
                  "expected_multi_assets"}
# 第二阶段（约定 §2.6）：各接口末尾追加的键
ORDER_S2_KEYS = ["ref_price", "exchange_order_id", "reason", "exchange_status", "verify_result"]
TRADE_S2_KEYS = ["entry_reason", "entry_order_id", "entry_fill_price", "entry_fee", "exit_fee", "fee_asset", "funding",
                 "fee_known", "funding_known", "cost_note", "cost_basis", "est_exit_price", "est_gross_pnl",
                 "notional_usdt", "timeframe_short", "timeframe_long", "signal_ms", "entry_cycle_id", "exit_cycle_id",
                 "settings_version", "entry_leverage", "entry_margin_mode"]
SYMBOL_CYCLE_KEYS = ["cycle_id", "program", "timeframe", "timeframe_long", "group_no", "started_ms", "fetch_delay_ms",
                     "duration_ms", "prev_dmr", "dmr", "long_dmr", "long_trend", "cross_signal", "final_signal",
                     "signal", "source", "action", "permit", "permit_reason", "error"]
LIST_ENDPOINTS = ("/positions", "/positions/external", "/orders", "/trades", "/stats", "/watchlist",
                  "/candles?symbol=EULUSDT&tf=30m&limit=5", "/engine/symbols", "/engine/symbols/EULUSDT",
                  "/engine/fills")


# ---------------------------------------------------------------- 名单替身


def member(symbol: str, *, first_ms: int, score: str) -> ListMember:
    return ListMember(symbol=symbol, direction=PositionSide.LONG, score=Decimal(score), first_selected_ms=first_ms,
                      raw_code=symbol)


MEMBERS = (member("TIAUSDT", first_ms=T0 - 3_600_000, score="70"), member("EULUSDT", first_ms=T0 - 7_200_000, score="90"),
           member("APRUSDT", first_ms=T0 - 3_600_000, score="80"))
NOT_FETCHED = ListView(False, "尚未拉取名单", None, None, None, None, None, (), ())


def list_view(*, valid: bool = True, reason: str = "", snapshot_id: int = 1, business_date: str = TODAY) -> ListView:
    return ListView(valid, reason, snapshot_id, NOW, NOW + M30, business_date, "ok", MEMBERS,
                    (("XYZUSDT", "不在交易所的合约清单里"),))


class ListStub:
    """名单同步的替身：每 ``poll()`` 一次换成下一份视图；不发事件。"""

    def __init__(self, *views: ListView) -> None:
        self.views = list(views)
        self.view = NOT_FETCHED

    def current(self) -> ListView:
        return self.view

    async def poll(self) -> ListView:
        if self.views:
            self.view = self.views.pop(0)
        return self.view


# ---------------------------------------------------------------- 引擎模式的应用


class World:
    def __init__(self, kernel: EngineKernel, client: httpx.AsyncClient, engine: EngineLedgerKit | None,
                 stub: ListStub, clock: ManualClock, tmp_path: Path) -> None:
        self.kernel, self.client, self.engine, self.stub, self.clock = kernel, client, engine, stub, clock
        self.bridge = tmp_path / "bridge"

    async def get(self, path: str) -> Any:
        response = await self.client.get(BASE + path)
        assert response.status_code == 200, (path, response.status_code, response.text)
        return response.json()

    async def raw(self, path: str) -> httpx.Response:
        return await self.client.get(BASE + path)

    def tick(self, ms: int = 1000, *, beat: bool = True) -> None:
        """让门面的快照缓存过期（它按注入的时钟算新旧）；缺省同时让引擎的心跳跟上。"""
        self.clock.advance(ms)
        if beat and self.engine is not None:
            self.engine.heartbeat(self.clock.now_ms())

    def lose_engine(self) -> None:
        """引擎停了：70 秒没有新的心跳（账本读得到）。"""
        self.tick(70_000, beat=False)

    def hide_ledger(self) -> None:
        """引擎账本读不到：没有指向文件（原因码 pointer_missing）。"""
        os.unlink(self.bridge / "engine_current.json")
        self.tick(beat=False)

    async def poll_list(self) -> None:
        """名单同步拉取一次（作业），再把两个桥接文件重写一遍。"""
        await self.kernel.jobs["list_poll"]()
        await self.kernel.engine.writer.write_now()

    def watchlist_file(self) -> dict:
        return read_json(self.bridge / "control" / "watchlist.json")

    async def use_30m_2h(self) -> None:
        await self.kernel.config.set("timeframe_long", "2h", operator="test")
        await self.kernel.config.set("timeframe_short", "30m", operator="test")

    async def add_bars(self, symbol: str, timeframe: str, opens: list[int]) -> None:
        step = {"30m": M30, "2h": H2}[timeframe]
        bars = [Candle(open_ms, 1.0, 1.2, 0.9, 1.1, 100.0, open_ms + step - 1) for open_ms in opens]
        await self.kernel.ledger.write(repo_candles.upsert_bars, timeframe, {symbol: bars})


@asynccontextmanager
async def engine_app(tmp_path: Path, clock: ManualClock, *views: ListView, with_engine: bool = True):
    engine = make_engine(tmp_path / "bridge", heartbeat_ms=NOW) if with_engine else None
    stub = ListStub(*views)
    adapter = FakeAdapter()
    adapter.set_read("load_instruments", [make_instrument(symbol) for symbol in SYMBOLS])
    settings = load_settings({"DMR_ENV": "engine", "DMR_VAR_DIR": str(tmp_path / "var"),
                              "DMR_BACKUP_DIR": str(tmp_path / "backup"), "DMR_BRIDGE_DIR": str(tmp_path / "bridge")},
                             webui_root=tmp_path / "webui")
    kernel = build_kernel(settings, clock=clock, adapter=adapter, listsync=stub)
    try:
        await kernel.start(serve_http=False, run_jobs=False)
        headers = {"Authorization": f"Bearer {kernel.app.state.ctx.local_token}"}
        async with kernel.app.router.lifespan_context(kernel.app):
            transport = httpx.ASGITransport(app=kernel.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://kernel.test", headers=headers) as client:
                yield World(kernel, client, engine, stub, clock, tmp_path)
    finally:
        await kernel.stop()
        if engine is not None:
            engine.close()


def populate(engine: EngineLedgerKit) -> None:
    """一份有代表性的引擎账本：两笔持仓、六轮、账户快照、逐笔、止损记录、下单记录、成交、拦截事件。"""
    engine.add_position("EUL/USDT", "long", amount=10.0, entry_price=1.5, entry_ms=T0 - 20 * 60_000, version=3,
                        stop_price=1.4, stop_order_id="7001", kline_cycle_count=7, mark_price=1.6, unrealized_pnl=1.0,
                        updated_ms=T0 + 5000)
    engine.add_position("ZK/USDT", "short", amount=200.0, entry_price=0.05, entry_ms=T0 - 10 * 60_000,
                        origin="claimed", version=1, mark_price=0.049, unrealized_pnl=0.2, updated_ms=T0 + 5000)
    # 六轮，触发时间 T0-150 分 … T0（每 30 分一轮）
    for index in range(6):
        engine.add_cycle(trigger_ms=T0 - (5 - index) * M30, symbols=3, settings_version=4)
    for cycle_id in (1, 2):                                        # 4 轮之前才出现过的币
        engine.add_symbol_cycle(cycle_id, "OLD/USDT", dmr=9.0, long_dmr=9.9)
    for cycle_id, dmr, long_dmr in ((3, 0.3, 1.3), (4, 0.4, 1.4), (5, 0.5, 1.5), (6, 0.6, 1.6)):
        engine.add_symbol_cycle(cycle_id, "EUL/USDT", dmr=dmr, long_dmr=long_dmr, action="hold")
    engine.add_symbol_cycle(5, "APR/USDT", permit="denied", permit_reason="gate_closed")      # 上一轮被拦，这一轮没处理
    engine.add_symbol_cycle(6, "TIA/USDT", permit="denied", permit_reason="no_slot")           # 最近完成的一轮里被拦
    engine.add_account_snapshot(ts_ms=T0 + 13_000, cycle_id=6, equity=1000.5, available=900.25, untracked=[
        {"symbol": "EUL/USDT", "side": "long", "contracts": 10.0, "notional": 16.0},        # 引擎已经有记录：不算
        {"symbol": "APR/USDT:USDT", "side": "short", "contracts": 3.0, "notional": 4.5}])
    engine.add_trade("EUL/USDT", "long", exit_ms=T0 - 45 * 60_000, entry_ms=T0 - 90 * 60_000, exit_reason="signal",
                     gross_pnl=1.0, net_pnl=1.0)
    engine.add_trade("ZK/USDT", "short", exit_ms=T0 - 10 * 60_000, entry_ms=T0 - 40 * 60_000, model="m2",
                     origin="claimed", exit_reason="web_command", amount=100.0, entry_price=0.05, exit_price=0.055,
                     gross_pnl=-0.5, net_pnl=-0.5)
    engine.add_stop("EUL/USDT", "long", stop_price=1.40, ts_ms=T0 - 80 * 60_000)
    engine.add_stop("EUL/USDT", "long", stop_price=1.45, ts_ms=T0 - 60 * 60_000)
    engine.add_order(order_row_open("EUL/USDT", ts_ms=T0 - 90 * 60_000, client_order_id="dmr-open-1"))
    engine.add_order(order_row_stop_place("EUL/USDT", ts_ms=T0 - 80 * 60_000, client_order_id="dmr-stop-1"))
    engine.add_order(order_row_stop_cancel(None, ts_ms=T0 - 60 * 60_000))                       # 撤止损：没有方向、数量、币种
    engine.add_order(order_row_close("ZK/USDT", position_side="SHORT", ts_ms=T0 - 10 * 60_000,
                                     client_order_id="dmr-close-1"))
    engine.add_fill("EUL/USDT", exchange_trade_id="t-1", ts_ms=T0 - 90 * 60_000)
    engine.add_gate_event(reason="no_slot", symbol="EUL/USDT", ts_ms=T0 - 30 * 60_000, cycle_id=5)


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock(NOW)


# ---------------------------------------------------------------- /state


async def test_state_has_21_top_level_keys_with_the_first_20_in_the_existing_order(tmp_path, clock):
    async with engine_app(tmp_path, clock, list_view()) as world:
        populate(world.engine)
        await world.poll_list()
        world.tick()
        state = await world.get("/state")
        assert list(state) == STATE_KEYS + ["engine"]
        assert (state["env"], state["standin"], state["time_ms"]) == ("engine", False, clock.now_ms())
        assert state["model"]["active"] == "m1" and state["model"]["gate"] == "stopped"
        assert state["model3"]["startable"] is False and state["model3"]["start_refusal"] == "引擎模式不支持模型 3"
        assert list(state["button_meanings"]) == ["start", "stop", "partial_close", "close_all"]
        assert "引擎" in state["button_meanings"]["start"]
        assert state["me"]["principal"] == "cli"                       # 本机令牌

        assert list(state["allowed"]) == OPERATION_KEYS
        for key in ("takeover", "ignore", "restore", "cancel_takeover", "hand_stop_to_system"):
            assert state["allowed"][key] == {"allowed": False, "reason": "引擎模式不提供逐仓接管操作",
                                             "needs_live_read": False, "note": ""}
        assert state["allowed"]["abort"]["allowed"] is False
        assert state["allowed"]["abort"]["reason"] == "引擎模式的一键全平不能中止"
        assert state["allowed"]["stop"]["allowed"] is False            # 闸本来就是已停止：其余各项照内核的允许表
        assert state["allowed"]["close_all"]["allowed"] is True

        assert state["account"] == {"known": True, "equity": "1000.5", "available": "900.25", "wallet": None,
                                    "at_ms": T0 + 13_000, "stale": False}
        assert state["stream"] == {"known": True, "state": "connected", "last_frame_ms": clock.now_ms(), "reason": ""}
        assert state["position_mode"] == {"known": True, "dual_side": True}
        assert state["restrictions"]["known"] is False
        assert state["limits"] == {"used": 2, "reserved": 0, "cap": 30, "stale": False, "leverage": "0.0",
                                   "leverage_cap": 10.0}
        assert state["reconcile"]["orders"]["known"] is False

        engine = state["engine"]
        assert engine["link"] == "ok" and engine["reason"] is None and engine["mode"] == "dry"
        assert engine["model"] == "m1" and engine["model_agrees"] is True and engine["gate_armed"] is True
        assert engine["boot_id"] == "boot-a" and engine["heartbeat_age_ms"] == 0
        assert engine["last_cycle"]["cycle_id"] == 6 and engine["settings_version_seen"] == 1
        assert engine["selfcheck"]["ok"] is True and engine["selfcheck"]["failed"] == []


async def test_state_risk_leaves_the_four_tripped_flags_null(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        populate(world.engine)
        world.tick()
        risk = (await world.get("/state"))["risk"]
        assert len(risk) == 26
        for key in RISK_TRIPPED:
            assert key in risk and risk[key] is None                  # 引擎没有这几项检查：填空，不填 false
        assert risk["loaded"] is True and risk["day"] == TODAY and risk["equity"] == "1000.5"
        assert risk["stale"] is False and risk["reasons"] == [] and risk["limits_missing"] == []


async def test_state_engine_bridge_shows_what_the_engine_was_actually_given(tmp_path, clock):
    async with engine_app(tmp_path, clock, list_view()) as world:
        await world.poll_list()
        bridge = (await world.get("/state"))["engine"]["bridge"]
        assert bridge["dir"] == str(world.bridge) and bridge["kernel_boot_id"] == world.kernel.engine.kernel_boot_id
        assert bridge["settings_written"] is True and bridge["settings_ok"] is True
        assert bridge["settings_problem"] is None and bridge["settings_written_ms"] == NOW
        assert bridge["watchlist_written"] is True and bridge["watchlist_written_ms"] == NOW
        assert bridge["watchlist_valid"] is True and bridge["watchlist_members"] == 3
        effective = bridge["effective"]
        assert set(effective) == EFFECTIVE_KEYS
        on_disk = read_json(world.bridge / "control" / "settings.json")
        assert effective == {key: on_disk[key] for key in EFFECTIVE_KEYS}
        # 引擎模式的初值：单笔金额 10、周期 30m / 2h；页面显示引擎用的值取这里，不取 /config
        assert effective["trade_notional_usdt"] == 10.0 and effective["live_confirm"] is False
        assert (effective["timeframe_short"], effective["timeframe_long"]) == ("30m", "2h")
        assert effective["gate"] == "stopped" and effective["leverage_cap"] == 10.0


async def test_the_list_verdict_is_the_same_in_state_in_the_watchlist_page_and_in_the_file(tmp_path, clock):
    views = (
        list_view(),                                                             # 正常
        list_view(valid=False, reason="接口不可达：TimeoutError"),                 # 最近一次拉取超时
        list_view(valid=False, reason="接口返回 valid=false"),                    # 平台说无效
        list_view(valid=False, reason="接口不可达：TimeoutError"),                 # 之后再超时：仍然无效
        list_view(snapshot_id=2),                                                # 再成功采用
        list_view(snapshot_id=3, business_date=YESTERDAY),                       # 业务日期是昨天
    )
    expected = (True, True, False, False, True, False)
    async with engine_app(tmp_path, clock, *views) as world:
        seen = []
        for _ in views:
            await world.poll_list()
            state, page, on_disk = await world.get("/state"), await world.get("/watchlist"), world.watchlist_file()
            assert state["list"]["valid"] is page["valid"] is on_disk["valid"]
            assert (state["list"]["reason"] or None) == (page["reason"] or None) == on_disk["reason"]
            assert state["list"]["member_count"] == len(page["members"]) == len(on_disk["members"])
            assert state["list"]["known"] is True and state["list"]["valid_until_ms"] == on_disk["valid_until_ms"]
            seen.append((state["list"]["valid"], state["list"]["reason"]))
        assert tuple(valid for valid, _ in seen) == expected
        assert seen[0][1] == ""
        assert seen[1][1].startswith("接口不可达")                               # 还有效，但最近一次没拉到
        assert "valid=false" in seen[3][1] and "最近一次：接口不可达" in seen[3][1]
        assert seen[5][1] == "business_date_not_today"


async def test_state_before_any_list_fetch(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        state = await world.get("/state")
        assert state["list"] == {"known": True, "valid": False, "reason": "尚未拉取名单", "member_count": 0,
                                 "valid_until_ms": 0}
        assert world.watchlist_file()["valid"] is False


# ---------------------------------------------------------------- 持仓


async def test_positions_come_from_the_engine_ledger_with_the_existing_30_keys(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        populate(world.engine)
        world.tick()
        body = await world.get("/positions")
        assert set(body) == {"items", "engine"} and set(body["engine"]) == NOTE_KEYS
        assert [(item["symbol"], item["side"]) for item in body["items"]] == [("EULUSDT", "LONG"), ("ZKUSDT", "SHORT")]
        eul, zk = body["items"]
        assert list(eul) == POSITION_KEYS + ["quote_ms"] and list(zk) == POSITION_KEYS + ["quote_ms"]   # 第二阶段 K-5
        assert eul["id"] == position_id("short", "EUL/USDT", "long", T0 - 20 * 60_000)
        assert (eul["qty"], eul["avg_price"], eul["stop_price"], eul["version"]) == ("10.0", "1.5", "1.4", 3)
        assert (eul["mark_price"], eul["unrealized_pnl"]) == ("1.6", "1.0")
        assert eul["ownership"] == "strategy" and eul["status"] == "managed" and eul["protection_state"] == "system"
        assert eul["has_stop_on_exchange"] is True and eul["has_unconfirmed_orders"] is False
        assert zk["ownership"] == "takeover" and zk["protection_state"] == "none"
        assert zk["has_stop_on_exchange"] is False and zk["stop_price"] is None
        counts = (await world.get("/state"))["counts"]
        assert counts == {"managed": 2, "unprotected": 1, "taking_over": 0, "closing": 0, "pending": 0, "external": 1}


async def test_external_positions_leave_out_what_the_engine_already_holds(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        populate(world.engine)                  # 未记录清单：EUL 多（引擎已有记录）、APR 空（没有记录）
        world.tick()
        body = await world.get("/positions/external")
        assert [(item["symbol"], item["side"]) for item in body["items"]] == [("APRUSDT", "SHORT")]
        item = body["items"][0]
        assert list(item) == POSITION_KEYS
        assert item["status"] == "pending" and item["ownership"] == "none" and item["qty"] == "3.0"
        assert set(body["engine"]) == NOTE_KEYS
        state = await world.get("/state")
        assert state["counts"]["external"] == 1
        assert state["reconcile"]["positions"] == {"known": True, "last_ms": T0 + 13_000, "status": "mismatch"}


async def test_everything_untracked_already_held_means_reconciled(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        world.engine.add_position("EUL/USDT", "long")
        world.engine.add_position("ZK/USDT", "short", origin="claimed")
        world.engine.add_account_snapshot(ts_ms=T0 + 13_000, untracked=[
            {"symbol": "EUL/USDT", "side": "long", "contracts": 10.0, "notional": 15.0},
            {"symbol": "ZK/USDT", "side": "short", "contracts": 200.0, "notional": 10.0}])
        world.tick()
        assert (await world.get("/positions/external"))["items"] == []
        assert len((await world.get("/positions"))["items"]) == 2
        state = await world.get("/state")
        assert state["counts"]["external"] == 0
        assert state["reconcile"]["positions"]["status"] == "ok"


# ---------------------------------------------------------------- 订单、逐笔、统计


async def test_orders_are_the_recent_order_events_plus_the_stops_on_the_positions(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        populate(world.engine)
        world.tick()
        body = await world.get("/orders")
        assert list(body) == ["system", "exchange_open", "exchange_algo", "snapshot_ms", "engine"]
        system = body["system"]
        assert [item["kind"] for item in system] == ["close", "stop_cancel", "stop_place", "open"]     # 新的在前
        assert all(list(item) == ORDER_KEYS + ORDER_S2_KEYS for item in system)
        cancel = system[1]
        assert cancel["side"] is None and cancel["position_side"] is None and cancel["qty"] is None
        assert cancel["symbol"] is None and cancel["client_order_id"] is None and cancel["state"] == "CANCELLED"
        assert system[0]["symbol"] == "ZKUSDT" and system[0]["side"] == "BUY" and system[0]["state"] == "FILLED"
        assert system[2]["trigger_price"] == "1.4" and system[2]["state"] == "ACKNOWLEDGED"
        assert body["exchange_open"] == []
        assert len(body["exchange_algo"]) == 1
        stop = body["exchange_algo"][0]
        assert (stop["algo_id"], stop["symbol"], stop["side"], stop["position_side"], stop["trigger_price"]) == (
            "7001", "EULUSDT", "SELL", "LONG", "1.4")
        assert body["snapshot_ms"] == T0 + 12_000                      # 最新一轮结束的时间


async def test_trades_carry_the_existing_keys_plus_four_engine_ones(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        populate(world.engine)
        world.tick()
        body = await world.get("/trades")
        assert body["total"] == 2 and set(body["engine"]) == NOTE_KEYS
        assert [item["symbol"] for item in body["items"]] == ["ZKUSDT", "EULUSDT"]            # 新的在前
        zk, eul = body["items"]
        assert list(zk) == TRADE_KEYS + TRADE_EXTRA_KEYS + [key for key in TRADE_S2_KEYS if key not in TRADE_KEYS]
        assert (zk["side"], zk["ownership"], zk["model"], zk["exit_reason"]) == ("SHORT", "takeover", "m2", "manual")
        assert (zk["engine_exit_reason"], zk["pnl_is_estimate"], zk["mode"], zk["program"]) == (
            "web_command", True, "dry", "short")
        assert (zk["gross_pnl"], zk["net_pnl"], zk["close_ms"]) == ("-0.5", "-0.5", T0 - 10 * 60_000)
        assert zk["position_id"] == position_id("short", "ZK/USDT", "short", T0 - 40 * 60_000)
        assert (eul["exit_reason"], eul["engine_exit_reason"], eul["open_avg"], eul["close_avg"]) == (
            "signal", "signal", "1.5", "1.6")


@pytest.mark.parametrize("query, symbols", [
    ("?symbol=eulusdt", ["EULUSDT"]),
    ("?symbol=EUL-USD", []),                                     # 换不成引擎的写法
    ("?ownership=strategy", ["EULUSDT"]),
    ("?ownership=takeover", ["ZKUSDT"]),
    ("?ownership=ai", []),
    ("?ownership=none", []),
    ("?model=M2", ["ZKUSDT"]),
    ("?side=long", ["EULUSDT"]),
    ("?side=SHORT", ["ZKUSDT"]),
    (f"?since_ms={T0 - 10 * 60_000}", ["ZKUSDT"]),               # 按平仓时间，含两端
    (f"?until_ms={T0 - 45 * 60_000}", ["EULUSDT"]),
    ("?order=asc", ["EULUSDT", "ZKUSDT"]),
    ("?limit=1", ["ZKUSDT"]),
])
async def test_trade_filters_are_translated_for_the_engine_ledger(tmp_path, clock, query, symbols):
    async with engine_app(tmp_path, clock) as world:
        populate(world.engine)
        world.tick()
        body = await world.get("/trades" + query)
        assert [item["symbol"] for item in body["items"]] == symbols
        assert body["total"] == (2 if query in ("?order=asc", "?limit=1") else len(symbols))


@pytest.mark.parametrize("path, message", [
    ("/trades?limit=0", None),
    ("/trades?order=sideways", "order 必须是 asc 或 desc"),
    ("/trades?ownership=nobody", None),
    ("/trades?side=up", None),
    ("/stats?group_by=color", None),
    ("/candles?tf=15m", "symbol 必须给出"),
    ("/candles?symbol=EULUSDT&tf=5m", "tf 必须是 30m、2h 之一"),
    ("/candles?symbol=EULUSDT&tf=30m&limit=abc", None),
    ("/engine/symbols/EUL-USD", None),
    ("/engine/symbols/EULUSDT?cycles=0", None),
    ("/engine/symbols/EULUSDT?cycles=201", None),
    ("/engine/fills?limit=abc", None),
    ("/engine/fills?limit=1001", None),
])
async def test_bad_parameters_are_rejected_with_422(tmp_path, clock, path, message):
    async with engine_app(tmp_path, clock) as world:
        response = await world.raw(path)
        assert response.status_code == 422, response.text
        assert response.json()["code"] == "invalid"
        if message is not None:
            assert response.json()["message"] == message


async def test_stats_are_computed_from_the_engine_trades_by_the_existing_function(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        populate(world.engine)
        world.tick()
        body = await world.get("/stats")
        assert list(body) == ["overall", "groups", "mixed", "engine", "engine_cost", "engine_extra"]
        assert body["overall"]["count"] == 2 and body["overall"]["net_pnl"] == "0.5"
        assert [group["key"] for group in body["groups"]] == ["m1", "m2"]
        by_owner = await world.get("/stats?group_by=ownership")
        assert [group["key"] for group in by_owner["groups"]] == ["strategy", "takeover"]
        windowed = await world.get(f"/stats?since_ms={T0 - 10 * 60_000}")
        assert windowed["overall"]["count"] == 1


# ---------------------------------------------------------------- 名单页、任务页


async def test_watchlist_members_are_ordered_and_avoid_reason_only_reflects_the_last_finished_cycle(tmp_path, clock):
    async with engine_app(tmp_path, clock, list_view()) as world:
        populate(world.engine)
        await world.poll_list()
        world.tick()
        body = await world.get("/watchlist")
        assert list(body) == ["valid", "reason", "fetched_ms", "valid_until_ms", "business_date", "members",
                              "rejected", "rules_refreshed_ms", "per_symbol_effective", "engine"]
        assert body["valid"] is True and body["business_date"] == TODAY and body["fetched_ms"] == NOW
        # 按（首次入选时间, 分数高的在前, 币种）
        assert [item["symbol"] for item in body["members"]] == ["EULUSDT", "APRUSDT", "TIAUSDT"]
        eul, apr, tia = body["members"]
        assert list(eul) == ["symbol", "direction", "score", "first_selected_ms", "held", "avoid_reason",
                             "notional_usdt", "exchange_leverage", "margin_mode", "open_hold", "avoid_detail"]
        # 分数是字符串；整数分数不带小数（P4 约定 §4.8，和缺省模式相同）
        assert (eul["direction"], eul["score"], eul["first_selected_ms"]) == ("LONG", "90", T0 - 7_200_000)
        assert eul["held"] is True and apr["held"] is False and tia["held"] is False
        assert tia["avoid_reason"] == "no_slot"          # 最近完成的那一轮里被拦
        assert apr["avoid_reason"] is None               # 它最新的一行是上一轮的：不拿几轮之前的原因当现在的
        assert eul["avoid_reason"] is None
        assert body["rejected"] == [{"code": "XYZUSDT", "reason": "不在交易所的合约清单里"}]


async def test_engine_symbols_is_the_union_of_list_held_and_recent_and_drops_old_ones(tmp_path, clock):
    async with engine_app(tmp_path, clock, list_view()) as world:
        populate(world.engine)
        await world.poll_list()
        world.tick()
        body = await world.get("/engine/symbols")
        assert list(body) == ["items", "cycle", "engine"]
        names = [item["symbol"] for item in body["items"]]
        assert names == ["EULUSDT", "APRUSDT", "TIAUSDT", "ZKUSDT"]        # 名单里的在前，其余按币种
        assert "OLDUSDT" not in names                                      # 只在 4 轮之前出现过
        by_name = {item["symbol"]: item for item in body["items"]}
        eul = by_name["EULUSDT"]
        assert list(eul) == ["symbol", "in_list", "first_selected_ms", "direction", "score", "held", "position", "last",
                             "notional_usdt", "open_hold"]
        assert eul["in_list"] is True and eul["held"] is True
        assert list(eul["position"]) == ["position_id", "side", "qty", "avg_price", "stop_price", "stop_on_exchange",
                                         "stop_cycle", "ownership", "timeframe_short", "timeframe_long", "version",
                                         "updated_ms"]
        assert eul["position"]["stop_on_exchange"] is True and eul["position"]["stop_cycle"] == 7
        assert list(eul["last"]) == SYMBOL_CYCLE_KEYS
        assert eul["last"]["cycle_id"] == 6 and eul["last"]["dmr"] == 0.6 and eul["last"]["action"] == "hold"
        zk = by_name["ZKUSDT"]
        assert zk["in_list"] is False and zk["held"] is True and zk["last"] is None
        assert zk["position"]["stop_on_exchange"] is False and zk["position"]["ownership"] == "takeover"
        assert by_name["APRUSDT"]["last"]["cycle_id"] == 5 and by_name["APRUSDT"]["position"] is None
        assert by_name["TIAUSDT"]["last"]["permit_reason"] == "no_slot"
        assert body["cycle"]["cycle_id"] == 6 and body["cycle"]["duration_ms"] == 10_000


async def test_engine_symbol_detail_and_fills(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        populate(world.engine)
        world.tick()
        detail = await world.get("/engine/symbols/eulusdt?cycles=3")
        assert list(detail) == ["symbol", "cycles", "orders", "gate_events", "engine"]
        assert detail["symbol"] == "EULUSDT"
        assert [row["cycle_id"] for row in detail["cycles"]] == [6, 5, 4]              # 新的在前，最多 3 条
        assert list(detail["cycles"][0]) == ["id"] + SYMBOL_CYCLE_KEYS
        assert [item["kind"] for item in detail["orders"]] == ["stop_place", "open"]
        assert all(list(item) == ORDER_KEYS + ORDER_S2_KEYS for item in detail["orders"])
        assert detail["gate_events"] == [{"id": 1, "ts_ms": T0 - 30 * 60_000, "cycle_id": 5, "reason": "no_slot",
                                          "symbol": "EULUSDT", "detail": None}]
        assert len((await world.get("/engine/symbols/EULUSDT"))["cycles"]) == 4

        fills = await world.get("/engine/fills")
        assert list(fills) == ["items", "engine"]
        assert fills["items"] == [{
            "id": 1, "exchange_trade_id": "t-1", "exchange_order_id": "9001", "symbol": "EULUSDT", "side": "BUY",
            "position_side": "LONG", "qty": "10.0", "price": "1.5", "fee": "0.006", "fee_asset": "USDT",
            "realized_pnl": "0.0", "ts_ms": T0 - 90 * 60_000}]
        assert (await world.get("/engine/fills?symbol=ZKUSDT"))["items"] == []
        assert (await world.get("/engine/fills?symbol=ZK-USD"))["items"] == []
        assert len((await world.get("/engine/fills?symbol=eulusdt&limit=1"))["items"]) == 1


# ---------------------------------------------------------------- K 线和 DMR 曲线


async def test_candles_take_the_dmr_curve_from_the_engine_ledger_and_never_compute_it(tmp_path, clock, monkeypatch):
    calls: list[tuple] = []
    original = algo_dmr.dmr

    def counting(*args: Any, **kwargs: Any):
        calls.append(args)
        return original(*args, **kwargs)

    def exploding(*args: Any, **kwargs: Any):
        raise AssertionError("引擎模式不应当调用内核的 DMR 算法")

    monkeypatch.setattr(algo_dmr, "dmr", counting)
    monkeypatch.setattr(routes_read, "dmr_series", exploding)
    async with engine_app(tmp_path, clock) as world:
        populate(world.engine)
        await world.use_30m_2h()
        opens_30m = [T0 - 5 * M30, T0 - 4 * M30, T0 - 3 * M30, T0 - 2 * M30, T0 - M30]
        await world.add_bars("EULUSDT", "30m", opens_30m)
        await world.add_bars("EULUSDT", "2h", [T0 - 2 * H2, T0 - H2])
        world.tick()

        body = await world.get("/candles?symbol=eulusdt&tf=30m&limit=5")
        assert list(body) == ["candles", "dmr", "dmr_source", "trades", "stops", "engine"]
        assert body["dmr_source"] == "engine_ledger"
        assert [bar[0] for bar in body["candles"]] == opens_30m and len(body["candles"][0]) == 6
        # 每个值就是假账本里对应那一轮记下的数；引擎没有跑到的 K 线是 null；还没收盘那根上的值（第 6 轮）不在这里
        assert body["dmr"] == [[opens_30m[0], None], [opens_30m[1], None], [opens_30m[2], 0.3], [opens_30m[3], 0.4],
                               [opens_30m[4], 0.5]]
        assert body["trades"] == [{
            "position_id": position_id("short", "EUL/USDT", "long", T0 - 90 * 60_000), "side": "LONG",
            "open_ms": T0 - 90 * 60_000, "open_price": "1.5", "close_ms": T0 - 45 * 60_000, "close_price": "1.6",
            "exit_reason": "signal"}]
        assert [list(segment) for segment in body["stops"]] == [["position_id", "price", "from_ms", "to_ms"]] * 2
        assert [(segment["price"], segment["from_ms"], segment["to_ms"]) for segment in body["stops"]] == [
            ("1.4", T0 - 80 * 60_000, T0 - 60 * 60_000), ("1.45", T0 - 60 * 60_000, T0 - 45 * 60_000)]

        # 长周期的图：取 long_dmr；一根 2h 的 K 线里有几轮，取轮次号最大的那一轮的值
        long_body = await world.get("/candles?symbol=EULUSDT&tf=2h&limit=2")
        assert long_body["dmr"] == [[T0 - 2 * H2, None], [T0 - H2, 1.5]]
        assert long_body["dmr_source"] == "engine_ledger"

        refused = await world.raw("/candles?symbol=EULUSDT&tf=15m")
        assert refused.status_code == 422 and refused.json()["message"] == "tf 必须是 30m、2h 之一"
        # 没有 K 线的币：空表，仍带来源和注记
        empty = await world.get("/candles?symbol=ZKUSDT&tf=30m")
        assert empty["candles"] == [] and empty["dmr"] == [] and empty["dmr_source"] == "engine_ledger"
        assert empty["trades"] == [] and empty["stops"] == [] and set(empty["engine"]) == NOTE_KEYS
    assert calls == []                                            # 内核的 DMR 算法一次都没有被调用


# ---------------------------------------------------------------- 引擎注记；ok、lost、missing


async def test_every_list_response_carries_the_engine_note(tmp_path, clock):
    async with engine_app(tmp_path, clock, list_view()) as world:
        populate(world.engine)
        await world.use_30m_2h()
        await world.add_bars("EULUSDT", "30m", [T0 - M30])
        await world.poll_list()
        world.tick()
        for path in LIST_ENDPOINTS:
            body = await world.get(path)
            assert body["engine"] == {"link": "ok", "mode": "dry", "as_of_ms": clock.now_ms(), "reason": None}, path


async def test_a_lost_engine_still_shows_its_last_records_marked_as_such(tmp_path, clock):
    async with engine_app(tmp_path, clock, list_view()) as world:
        populate(world.engine)
        await world.use_30m_2h()
        await world.add_bars("EULUSDT", "30m", [T0 - 3 * M30, T0 - 2 * M30, T0 - M30])
        await world.poll_list()
        world.tick()
        last_beat = clock.now_ms()
        world.lose_engine()                                       # 70 秒没有心跳

        for path in LIST_ENDPOINTS:
            note = (await world.get(path))["engine"]
            assert note["link"] == "lost" and note["as_of_ms"] == last_beat and note["mode"] == "dry", path
            assert note["reason"] == "引擎心跳已 70 秒没有更新"
        assert len((await world.get("/positions"))["items"]) == 2          # 仍是账本里的数据：最后一次记录
        assert (await world.get("/trades"))["total"] == 2
        assert len((await world.get("/orders"))["system"]) == 4
        candles = await world.get("/candles?symbol=EULUSDT&tf=30m&limit=3")
        assert [point[1] for point in candles["dmr"]] == [0.3, 0.4, 0.5] and len(candles["trades"]) == 1

        state = await world.get("/state")
        assert state["engine"]["link"] == "lost" and state["engine"]["heartbeat_age_ms"] == 70_000
        assert state["stream"]["state"] == "interrupted" and state["stream"]["last_frame_ms"] == last_beat
        assert state["account"]["known"] is True and state["account"]["stale"] is True
        assert state["limits"]["stale"] is True and state["risk"]["stale"] is True
        assert state["counts"]["managed"] == 2


async def test_an_unreadable_ledger_gives_empty_lists_and_the_reason_code(tmp_path, clock):
    async with engine_app(tmp_path, clock, list_view()) as world:
        populate(world.engine)
        await world.use_30m_2h()
        await world.add_bars("EULUSDT", "30m", [T0 - 2 * M30, T0 - M30])
        await world.poll_list()
        world.hide_ledger()

        note = {"link": "missing", "mode": None, "as_of_ms": None, "reason": "pointer_missing"}
        assert await world.get("/positions") == {"items": [], "engine": note}
        assert await world.get("/positions/external") == {"items": [], "engine": note}
        assert await world.get("/orders") == {"system": [], "exchange_open": [], "exchange_algo": [],
                                              "snapshot_ms": None, "engine": note}
        assert await world.get("/trades") == {"items": [], "total": 0, "engine": note}
        stats = await world.get("/stats")
        assert stats["overall"]["count"] == 0 and stats["groups"] == [] and stats["engine"] == note
        assert await world.get("/engine/symbols") == {"items": [], "cycle": None, "engine": note}
        assert await world.get("/engine/symbols/EULUSDT") == {"symbol": "EULUSDT", "cycles": [], "orders": [],
                                                             "gate_events": [], "engine": note}
        assert await world.get("/engine/fills") == {"items": [], "engine": note}

        # 不依赖引擎的部分照常：名单、K 线
        page = await world.get("/watchlist")
        assert page["valid"] is True and len(page["members"]) == 3 and page["engine"] == note
        assert all(item["held"] is False and item["avoid_reason"] is None for item in page["members"])
        candles = await world.get("/candles?symbol=EULUSDT&tf=30m&limit=2")
        assert len(candles["candles"]) == 2 and candles["dmr_source"] == "engine_ledger"
        assert [point[1] for point in candles["dmr"]] == [None, None]
        assert candles["trades"] == [] and candles["stops"] == [] and candles["engine"] == note

        state = await world.get("/state")
        assert list(state) == STATE_KEYS + ["engine"]
        assert state["engine"]["link"] == "missing" and state["engine"]["reason"] == "pointer_missing"
        assert state["engine"]["mode"] is None and state["engine"]["bridge"]["settings_written"] is True
        assert state["account"]["known"] is False and state["account"]["stale"] is True
        assert state["counts"] == {"managed": 0, "unprotected": 0, "taking_over": 0, "closing": 0, "pending": 0,
                                   "external": 0}
        assert state["stream"]["state"] == "stopped" and state["stream"]["reason"] == "pointer_missing"
        assert state["reconcile"]["positions"]["known"] is False and state["risk"]["loaded"] is False
        assert state["list"]["valid"] is True                      # 名单不依赖引擎


async def test_the_kernel_answers_when_no_engine_has_ever_run(tmp_path, clock):
    async with engine_app(tmp_path, clock, with_engine=False) as world:
        state = await world.get("/state")
        assert state["engine"]["link"] == "missing" and state["engine"]["reason"] == "pointer_missing"
        assert (await world.get("/positions"))["items"] == []
        assert (await world.get("/engine/symbols"))["items"] == []


# ---------------------------------------------------------------- 别的接口


async def test_health_reports_the_engine_environment_and_the_untouched_endpoints_still_work(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        health = await world.get("/health")
        assert health["env"] == "engine" and health["status"] == "ok"
        assert "items" in await world.get("/oplog") and "items" in await world.get("/alerts")
        config = await world.get("/config")
        assert any(item["key"] == "timeframe_short" for item in config["items"])
        assert (await world.raw("/operations/no-such-op")).status_code == 404


async def test_takeover_is_not_offered_and_there_are_no_dev_routes(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        takeover = await world.client.post(BASE + "/ops/takeover", json={"anything": 1})
        assert takeover.status_code == 501 and takeover.json()["code"] == "not_implemented"
        for path in ("/ops/ignore", "/ops/restore", "/ops/cancel_takeover", "/ops/hand_stop_to_system"):
            assert (await world.client.post(BASE + path, json={})).status_code == 501
        dev = await world.client.post(BASE + "/dev/test_open", json={})
        assert dev.status_code == 404
        unknown = await world.raw("/no/such/endpoint")
        assert unknown.status_code == 404 and unknown.json()["message"] == "没有这个接口（或不支持这种请求方法）"


# ====================================================================== P4 §2.3：/config 的 effective（追加）
#
# 引擎模式的 /config 每项 19 个键；effective 是引擎实际拿到的值（最近一次落盘的 settings.json 里的同名项），写法能和
# value 直接比：设置文件里的 10.0 给出 "10"，空给 null，不写给引擎的项给 null。

CONFIG_ITEM_KEYS = ["key", "group", "label", "value", "default", "min", "max", "choices", "unit", "apply",
                    "affects_existing", "required_for_live", "requires_deploy_switch", "note",
                    "engine_used", "editable_by", "nullable", "engine_only", "effective",
                    "kind"]                                                     # 第二阶段 K-1：第 20 个键
WRITTEN_TO_ENGINE = {"trade_notional_usdt": "trade_notional_usdt", "timeframe_short": "timeframe_short",
                     "timeframe_long": "timeframe_long", "max_symbols": "max_symbols",
                     "engine_capital_usdt": "capital_usdt", "engine_leverage_cap": "leverage_cap",
                     "engine_live_confirm": "live_confirm", "engine_long_program": "long_program",
                     # 第二阶段 K-2 第 6 条
                     "trade_notional_by_symbol": "trade_notional_by_symbol",
                     "engine_expected_leverage_max": "expected_leverage_max",
                     "engine_expected_margin_mode": "expected_margin_mode",
                     "engine_expected_multi_assets": "expected_multi_assets"}


async def config_items(world: World) -> dict[str, dict]:
    return {item["key"]: item for item in (await world.get("/config"))["items"]}


async def test_config_lists_seventy_three_items_with_nineteen_keys_and_effective_values(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        listed = (await world.get("/config"))["items"]
        assert len(listed) == 82 and all(list(item) == CONFIG_ITEM_KEYS for item in listed)
        items = {item["key"]: item for item in listed}
        on_disk = read_json(world.bridge / "control" / "settings.json")
        # 写给引擎的八项：effective 和 value 的写法相同，能直接比
        assert items["trade_notional_usdt"]["value"] == "10" and on_disk["trade_notional_usdt"] == 10.0
        assert items["trade_notional_usdt"]["effective"] == "10"              # 10.0 给出 "10"，不是 "10.0"
        assert items["engine_leverage_cap"]["value"] == "10" and on_disk["leverage_cap"] == 10.0
        assert items["engine_leverage_cap"]["effective"] == "10"
        assert items["engine_capital_usdt"]["value"] is None and on_disk["capital_usdt"] is None
        assert items["engine_capital_usdt"]["effective"] is None              # 空给 null
        assert items["max_symbols"]["value"] == 30 and items["max_symbols"]["effective"] == 30
        assert items["timeframe_short"]["effective"] == items["timeframe_short"]["value"] == on_disk["timeframe_short"]
        assert items["timeframe_long"]["effective"] == items["timeframe_long"]["value"] == on_disk["timeframe_long"]
        assert items["engine_live_confirm"]["effective"] is False and items["engine_live_confirm"]["value"] is False
        assert items["engine_long_program"]["effective"] is False and items["engine_long_program"]["value"] is False
        for key in WRITTEN_TO_ENGINE:
            assert items[key]["effective"] == items[key]["value"], key
        # 不写给引擎的项：null（含「单笔金额上限」，它只在内核一侧把关）
        assert items["trade_notional_max_usdt"]["effective"] is None and items["trade_notional_max_usdt"]["value"] == "100"
        for key, item in items.items():
            if key not in WRITTEN_TO_ENGINE:
                assert item["effective"] is None, key
        # 引擎模式多出的四个说明键
        assert items["trade_notional_usdt"]["editable_by"] == ["developer", "investor"]
        assert items["engine_live_confirm"]["editable_by"] == ["developer"]
        assert items["engine_capital_usdt"]["nullable"] is True and items["engine_capital_usdt"]["engine_only"] is True
        assert items["leverage"]["engine_used"] is False and items["heartbeat_s"]["engine_used"] is True
        assert (items["trade_notional_usdt"]["min"], items["trade_notional_usdt"]["max"]) == ("6", "100")
        assert items["trade_notional_usdt"]["apply"].startswith("引擎下一轮起的每一笔新开仓用新金额")


async def test_config_effective_follows_what_was_last_written_to_the_engine(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        config, writer = world.kernel.config, world.kernel.engine.writer
        await config.set("trade_notional_usdt", "12.5", operator="test")
        await config.set("engine_capital_usdt", "500", operator="test")
        await config.set("engine_leverage_cap", "2.50", operator="test")
        await config.set("engine_live_confirm", True, operator="test")
        await config.set("engine_long_program", True, operator="test")
        await config.set("max_symbols", 7, operator="test")
        await config.set("trade_notional_max_usdt", "50", operator="test")
        assert await writer.write_now() is True
        on_disk = read_json(world.bridge / "control" / "settings.json")
        assert (on_disk["trade_notional_usdt"], on_disk["capital_usdt"], on_disk["leverage_cap"]) == (12.5, 500.0, 2.5)
        assert (on_disk["live_confirm"], on_disk["long_program"], on_disk["max_symbols"]) == (True, True, 7)
        assert "trade_notional_max_usdt" not in on_disk and len(on_disk) == 17
        items = await config_items(world)
        assert (items["trade_notional_usdt"]["value"], items["trade_notional_usdt"]["effective"]) == ("12.5", "12.5")
        assert (items["engine_capital_usdt"]["value"], items["engine_capital_usdt"]["effective"]) == ("500", "500")
        assert items["engine_leverage_cap"]["value"] == "2.50" and items["engine_leverage_cap"]["effective"] == "2.5"
        assert items["engine_live_confirm"]["effective"] is True and items["engine_long_program"]["effective"] is True
        assert items["max_symbols"]["effective"] == 7 and type(items["max_symbols"]["effective"]) is int
        assert items["trade_notional_max_usdt"]["effective"] is None
        assert items["trade_notional_usdt"]["max"] == "50"                    # 范围的上限是「单笔金额上限」的现值
        # 和 /state 里给页面的「引擎实际拿到的值」是同一份
        effective = (await world.get("/state"))["engine"]["bridge"]["effective"]
        assert (effective["capital_usdt"], effective["leverage_cap"], effective["live_confirm"]) == (500.0, 2.5, True)


async def test_config_effective_differs_from_value_while_a_change_has_not_reached_the_engine(tmp_path, clock):
    """配置改了、设置文件还没重写（或者这一项不合格被回退）时，value 和 effective 不同，页面据此标出来。"""
    async with engine_app(tmp_path, clock) as world:
        writer = world.kernel.engine.writer
        world.kernel.config._values["engine_capital_usdt"] = Decimal("800")             # 直接改缓存：不发事件，不会重写
        items = await config_items(world)
        assert items["engine_capital_usdt"]["value"] == "800" and items["engine_capital_usdt"]["effective"] is None
        assert await writer.write_now() is True
        assert (await config_items(world))["engine_capital_usdt"]["effective"] == "800"
        # 不合格的值：闸对引擎是已停止，effective 是回退值，和配置值不同
        world.kernel.config._values["engine_leverage_cap"] = Decimal("99")              # 绕过校验，模拟被人改坏
        assert await writer.write_now() is True
        items = await config_items(world)
        assert items["engine_leverage_cap"]["value"] == "99" and items["engine_leverage_cap"]["effective"] == "10"
        assert read_json(world.bridge / "control" / "settings.json")["gate"] == "stopped"
        assert writer.status["settings_ok"] is False and "总杠杆上限" in writer.status["settings_problem"]


async def test_config_effective_is_null_for_every_item_before_anything_was_written(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        world.kernel.engine.writer._last_values = None                                  # 还没写成过
        items = await config_items(world)
        assert len(items) == 82 and all(item["effective"] is None for item in items.values())
        assert all(list(item) == CONFIG_ITEM_KEYS for item in items.values())


def test_effective_value_formats_numbers_the_way_config_values_are_written():
    from dmr_kernel.api.views import jsonable

    def shown(value: Any) -> Any:
        return jsonable(routes_read._effective_value(value))

    assert shown(10.0) == "10" and shown(100.0) == "100" and shown(6.0) == "6"
    assert shown(12.5) == "12.5" and shown(0.01) == "0.01" and shown(2.50) == "2.5"
    assert shown(1e30) == "1000000000000000000000000000000" and shown(1e-7) == "0.0000001"
    assert shown(None) is None and shown(True) is True and shown(False) is False
    assert shown("30m") == "30m" and shown(30) == 30 and type(shown(30)) is int
    assert shown(float("nan")) is None and shown(float("inf")) is None
    assert routes_read.ENGINE_EFFECTIVE_FIELDS == WRITTEN_TO_ENGINE
    from dmr_kernel.bridge.writer import BridgeValues
    assert set(WRITTEN_TO_ENGINE.values()) <= set(BridgeValues.__dataclass_fields__)


# ---------------------------------------------------------------- 修补轮三 FR3-K（P4 §13.0 N13 (2)，O1）
#
# 追加的用例，上面的用例一个字没动。

LINK_REFUSED = {"allowed": False, "reason": "引擎失联，不能启动或切换模型", "needs_live_read": False, "note": ""}
LINK_KEYS = ("start", "switch", "switch_confirm")


async def test_n13_2_a_lost_or_missing_engine_greys_out_start_and_switch(tmp_path, clock):
    async with engine_app(tmp_path, clock, list_view()) as world:
        populate(world.engine)
        world.tick()
        before = (await world.get("/state"))
        assert before["engine"]["link"] == "ok"
        assert before["allowed"]["start"]["allowed"] is True               # 链路正常、闸已停止：照内核的允许表
        assert all(before["allowed"][key] != LINK_REFUSED for key in LINK_KEYS)

        world.lose_engine()
        lost = await world.get("/state")
        assert lost["engine"]["link"] == "lost"
        for key in LINK_KEYS:
            assert lost["allowed"][key] == LINK_REFUSED, key
        assert lost["allowed"]["switch_cancel"] == before["allowed"]["switch_cancel"]   # 取消预览不受影响
        assert lost["allowed"]["close_all"] == before["allowed"]["close_all"]
        assert lost["allowed"]["stop"] == before["allowed"]["stop"]
        assert list(lost["allowed"]) == list(before["allowed"])

        world.hide_ledger()
        missing = await world.get("/state")
        assert missing["engine"]["link"] == "missing"
        for key in LINK_KEYS:
            assert missing["allowed"][key] == LINK_REFUSED, key


# ---------------------------------------------------------------- 修补轮四 FR4-K（X1 §11 V17 (2)，FR3-K-S4）
#
# 追加的用例，上面的用例一个字没动。

ROLE_REFUSED = {"allowed": False, "reason": "需要项目总开发师账号", "needs_live_read": False, "note": ""}


async def test_fr4_2_an_investor_still_sees_the_role_sentence_when_the_engine_is_lost(tmp_path, clock):
    """投资人在引擎失联（lost、missing）时，启动、切换三项和取消预览看到的仍是角色那句（角色覆盖在链路覆盖之后）。"""
    from dmr_kernel.api.auth import ScryptParams

    async with engine_app(tmp_path, clock, list_view()) as world:
        auth = world.kernel.app.state.services.auth
        auth._params = ScryptParams(n=2**4, r=1, p=1)                 # 只影响这里新建账号的口令哈希
        await auth.create_operator("inv1", "correct-horse-battery", role="investor")
        login = await world.client.post(BASE + "/auth/login",
                                        json={"username": "inv1", "password": "correct-horse-battery"})
        assert login.status_code == 200, login.text
        investor = {"Authorization": f"Bearer {login.json()['token']}"}

        async def investor_state() -> dict:
            response = await world.client.get(BASE + "/state", headers=investor)
            assert response.status_code == 200, response.text
            return response.json()

        populate(world.engine)
        world.tick()
        ok = await investor_state()
        assert ok["engine"]["link"] == "ok" and ok["me"]["role"] == "investor"
        for key in LINK_KEYS + ("switch_cancel",):
            assert ok["allowed"][key] == ROLE_REFUSED, key

        world.lose_engine()
        lost = await investor_state()
        assert lost["engine"]["link"] == "lost"
        for key in LINK_KEYS + ("switch_cancel",):
            assert lost["allowed"][key] == ROLE_REFUSED, key
        assert lost["allowed"]["close_all"] == ok["allowed"]["close_all"]
        assert list(lost["allowed"]) == list(ok["allowed"])

        world.hide_ledger()
        missing = await investor_state()
        assert missing["engine"]["link"] == "missing"
        for key in LINK_KEYS + ("switch_cancel",):
            assert missing["allowed"][key] == ROLE_REFUSED, key

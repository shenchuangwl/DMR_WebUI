"""第二阶段 S2-T-79（约定 §2.6「其他接口」、K-5）：引擎模式只读接口的新键、新分组、新接口与兜底。

- ``/stats``：新分组（program、timeframe、exit_reason、day、week、month）、``engine_cost``、``engine_extra``；不认识的分组 422。
- ``/engine/account_history``：缺省最近 7 天、``max_points`` 10–2000、等距抽样保留首尾、金额是字符串；缺省模式 404。
- ``/positions`` 的 ``quote_ms``；``/watchlist``、``/engine/symbols``、``/orders``、``/trades`` 的新键；``/config`` 的 ``kind``。
- 形状错误：往引擎账本的 ``engine_state`` 写坏的 ``open_holds``、``stop_missing``、``exchange_orders``、``account_config``，
  扩展列里放非数字金额——``/state``、``/positions``、``/watchlist``、``/engine/symbols``、``/orders``、``/trades`` 都答 200，
  原有键不变，坏掉的新键为 null；``/state.allowed`` 与没有坏数据时相同。
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from dmr_kernel.core.clock import ManualClock
from dmr_kernel.core.scheduler import build_kernel
from dmr_kernel.core.types import PositionSide
from dmr_kernel.listsync.sync import ListMember, ListView
from dmr_kernel.settings import load_settings
from tests.support.fake_adapter import FakeAdapter
from tests.unit.bridge.bridge_kit import T0, EngineLedgerKit, make_engine, order_row_open
from tests.unit.listsync.listsync_world import make_instrument

D = Decimal
NOW = T0 + 60_000
DAY_MS = 86_400_000
TODAY = "2026-12-02"
CAPS = json.dumps(["s2_guard", "open_holds", "clear_open_hold", "per_symbol_notional", "exchange_orders_check",
                   "account_config", "kline_freshness", "margin_precheck", "cost_ledger_v2"])
EXT_COLUMNS = {
    "trade": [("entry_order_id", "TEXT"), ("entry_fill_price", "REAL"), ("entry_fee", "REAL"), ("exit_fee", "REAL"),
              ("fee_asset", "TEXT"), ("funding", "REAL"), ("cost_note", "TEXT"), ("est_exit_price", "REAL"),
              ("est_gross_pnl", "REAL"), ("entry_reason", "TEXT"), ("entry_cycle_id", "INTEGER"),
              ("exit_cycle_id", "INTEGER"), ("signal_ms", "INTEGER"), ("timeframe_short", "TEXT"),
              ("timeframe_long", "TEXT"), ("notional_usdt", "REAL"), ("settings_version", "INTEGER"),
              ("entry_leverage", "INTEGER"), ("entry_margin_mode", "TEXT")],
    "position": [("entry_order_id", "TEXT"), ("entry_cycle_id", "INTEGER"), ("entry_reason", "TEXT"),
                 ("signal_ms", "INTEGER"), ("notional_usdt", "REAL"), ("settings_version", "INTEGER"),
                 ("leverage", "INTEGER"), ("margin_mode", "TEXT"), ("liquidation_price", "REAL"),
                 ("exchange_qty", "REAL"), ("exchange_seen_ms", "INTEGER"), ("qty_consistent", "INTEGER")],
    "order_event": [("sent_ms", "INTEGER"), ("exchange_status", "TEXT"), ("verify_result", "TEXT"),
                    ("verify_detail", "TEXT")],
    "account_snapshot": [("positions_ext", "TEXT"), ("exchange_orders", "TEXT"), ("holds", "TEXT")],
}


def migrate(kit: EngineLedgerKit) -> None:
    kit.begin()
    for table, columns in EXT_COLUMNS.items():
        for name, kind in columns:
            kit.conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{name}" {kind}')
    kit.commit()


def member(symbol: str, first_ms: int, score: str) -> ListMember:
    return ListMember(symbol=symbol, direction=PositionSide.LONG, score=D(score), first_selected_ms=first_ms,
                      raw_code=symbol)


VIEW = ListView(True, "", 1, NOW, NOW + 1_800_000, TODAY, "ok",
                (member("EULUSDT", T0 - 7_200_000, "90"), member("ZKUSDT", T0 - 3_600_000, "80")), ())


class ListStub:
    def __init__(self) -> None:
        self.view = VIEW

    def current(self) -> ListView:
        return self.view

    async def poll(self) -> ListView:
        return self.view


class World:
    def __init__(self, kernel, client: httpx.AsyncClient, engine: EngineLedgerKit, clock: ManualClock) -> None:
        self.kernel, self.client, self.engine, self.clock = kernel, client, engine, clock

    async def get(self, path: str) -> Any:
        response = await self.client.get(path)
        assert response.status_code == 200, (path, response.status_code, response.text)
        return response.json()

    def tick(self, ms: int = 1000) -> None:
        self.clock.advance(ms)
        self.engine.heartbeat(self.clock.now_ms())


@asynccontextmanager
async def engine_app(tmp_path: Path, *, migrated: bool = True):
    clock = ManualClock(NOW)
    engine = make_engine(tmp_path / "bridge", heartbeat_ms=NOW)
    if migrated:
        migrate(engine)
    adapter = FakeAdapter()
    adapter.set_read("load_instruments", [make_instrument(s) for s in ("EULUSDT", "ZKUSDT", "TIAUSDT")])
    settings = load_settings({"DMR_ENV": "engine", "DMR_VAR_DIR": str(tmp_path / "var"),
                              "DMR_BACKUP_DIR": str(tmp_path / "backup"), "DMR_BRIDGE_DIR": str(tmp_path / "bridge")},
                             webui_root=tmp_path / "webui")
    kernel = build_kernel(settings, clock=clock, adapter=adapter, listsync=ListStub())
    try:
        await kernel.start(serve_http=False, run_jobs=False)
        headers = {"Authorization": f"Bearer {kernel.app.state.ctx.local_token}"}
        async with kernel.app.router.lifespan_context(kernel.app):
            transport = httpx.ASGITransport(app=kernel.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://kernel.test/api/v1",
                                         headers=headers) as client:
                world = World(kernel, client, engine, clock)
                await kernel.jobs["list_poll"]()
                await kernel.engine.writer.write_now()
                yield world
    finally:
        await kernel.stop()
        engine.close()


def trades(engine: EngineLedgerKit) -> None:
    """三笔逐笔：两个程序、两种周期、三种平仓原因，跨两个 UTC 日、两周；一笔成本齐全。"""
    engine.add_trade("EUL/USDT", "long", exit_ms=T0 - 10_000, entry_ms=T0 - 70_000, gross_pnl=2.0, net_pnl=1.9,
                     fee=0.1, entry_fee=0.04, exit_fee=0.06, fee_asset="USDT", funding=0.0, pnl_is_estimate=0,
                     exit_reason="signal", timeframe_short="30m", program="short", mode="live")
    engine.add_trade("ZK/USDT", "short", exit_ms=T0 - DAY_MS, entry_ms=T0 - DAY_MS - 60_000, gross_pnl=-1.0,
                     net_pnl=-1.0, exit_reason="external_stop", timeframe_short="15m", program="long")
    engine.add_trade("TIA/USDT", "long", exit_ms=T0 - 7 * DAY_MS, entry_ms=T0 - 7 * DAY_MS - 60_000, gross_pnl=0.5,
                     net_pnl=0.5, exit_reason="stop", timeframe_short=None, program="short")


# ====================================================================== /stats


@pytest.mark.parametrize("group, keys", [
    ("program", ["long", "short"]),
    ("timeframe", ["15m", "30m", "unknown"]),
    ("exit_reason", ["external_stop", "signal", "stop"]),
    ("day", ["2026-11-25", "2026-12-01", "2026-12-02"]),
    ("week", ["2026-11-23", "2026-11-30"]),
    ("month", ["2026-11", "2026-12"]),
])
async def test_stats_engine_groups(tmp_path, group, keys):
    async with engine_app(tmp_path) as world:
        trades(world.engine)
        world.tick()
        body = await world.get(f"/stats?group_by={group}")
        assert list(body) == ["overall", "groups", "mixed", "engine", "engine_cost", "engine_extra"]
        assert [g["key"] for g in body["groups"]] == keys
        assert body["overall"]["count"] == 3 and sum(g["stats"]["count"] for g in body["groups"]) == 3
        assert body["mixed"]["count"] == 0


async def test_stats_engine_cost_extra_and_unknown_group(tmp_path):
    async with engine_app(tmp_path) as world:
        trades(world.engine)
        world.engine.add_account_snapshot(ts_ms=T0 - 5000, equity=1000.0, capital_basis=1000.0, gross_notional=50.0)
        world.engine.add_order({**order_row_open("EUL/USDT", ts_ms=T0 - 9000), "ref_price": 100.0, "avg_price": 100.2,
                                "result": "ok"})
        world.tick()
        body = await world.get("/stats")
        assert body["engine_cost"] == {"actual_count": 1, "estimate_count": 2, "fee_unknown_count": 2,
                                       "funding_unknown_count": 2}
        extra = body["engine_extra"]
        assert set(extra) == {"profit_factor", "max_drawdown", "max_loss_streak", "max_equity_drawdown_pct",
                              "net_return_pct", "capital_base", "avg_capital_usage", "execution"}
        assert extra["profit_factor"] == "2.4" and extra["max_loss_streak"] == 1 and extra["capital_base"] == "1000.0"
        assert extra["execution"]["open"]["count"] == 1
        assert D(extra["execution"]["open"]["slippage_bps"]["p50"]) == D("20")      # (100.2 − 100) ÷ 100 × 10000
        bad = await world.client.get("/stats?group_by=color")
        assert bad.status_code == 422 and bad.json()["message"] == (
            "group_by 必须是 model、ownership、side、symbol、program、timeframe、exit_reason、day、week、month 之一")


# ====================================================================== /engine/account_history


async def test_account_history_window_sampling_and_strings(tmp_path):
    async with engine_app(tmp_path) as world:
        for index in range(30):
            world.engine.add_account_snapshot(ts_ms=T0 - 29_000 + index * 1000, equity=1000.0 + index,
                                              available=900.5, capital_basis=1000.0, gross_notional=10.0)
        world.engine.add_account_snapshot(ts_ms=T0 - 8 * DAY_MS, equity=1.0)        # 7 天之前：缺省不取
        world.tick()
        body = await world.get("/engine/account_history")
        assert list(body) == ["items", "engine"] and len(body["items"]) == 30
        first = body["items"][0]
        assert list(first) == ["ts_ms", "equity", "available", "gross_notional", "capital_basis", "leverage"]
        assert first == {"ts_ms": T0 - 29_000, "equity": "1000.0", "available": "900.5", "gross_notional": "10.0",
                         "capital_basis": "1000.0", "leverage": "0.0"}
        sampled = (await world.get("/engine/account_history?max_points=10"))["items"]
        assert len(sampled) == 10 and sampled[0]["ts_ms"] == T0 - 29_000 and sampled[-1]["ts_ms"] == T0
        window = await world.get(f"/engine/account_history?since_ms={T0 - 9 * DAY_MS}&until_ms={T0 - 7 * DAY_MS}")
        assert [item["equity"] for item in window["items"]] == ["1.0"]
        for bad in ("max_points=9", "max_points=2001", "since_ms=abc", "until_ms=-1"):
            response = await world.client.get(f"/engine/account_history?{bad}")
            assert response.status_code == 422 and response.json()["code"] == "invalid", bad


def test_account_history_is_not_here_in_default_mode(kit):
    sess = kit.login()
    unknown = sess.get("/no/such/endpoint")
    for path in ("/engine/account_history", "/engine/account_history?max_points=abc"):
        response = sess.get(path)
        assert response.status_code == 404 and response.content == unknown.content


# ====================================================================== 其他接口的新键


async def test_positions_quote_ms_and_extension_columns(tmp_path):
    async with engine_app(tmp_path) as world:
        world.engine.add_position("EUL/USDT", "long", updated_ms=T0 + 7, leverage=5, margin_mode="cross",
                                  liquidation_price=0.8, exchange_qty=10.0, qty_consistent=1)
        world.tick()
        item = (await world.get("/positions"))["items"][0]
        assert list(item)[-1] == "quote_ms" and item["quote_ms"] == T0 + 7
        assert (item["leverage"], item["margin_mode"], item["liquidation_price"], item["exchange_qty"],
                item["consistent"]) == (5, "cross", "0.8", "10.0", True)


async def test_watchlist_symbols_orders_trades_and_config_new_keys(tmp_path):
    async with engine_app(tmp_path) as world:
        await world.kernel.config.set("trade_notional_by_symbol", {"EULUSDT": "20"}, operator="test")
        await world.kernel.engine.writer.write_now()
        world.engine.set_state("capabilities", CAPS, updated_ms=T0 + 1)
        world.engine.set_state("open_holds", json.dumps({"ZK/USDT": {"since_ms": T0, "items": [
            {"reason": "qty_mismatch", "since_ms": T0, "detail": "x", "cid": None}]}}), updated_ms=T0 + 1)
        world.engine.set_state("account_config", json.dumps({"status": "ok", "checked_ms": T0 + 2, "symbols": {
            "EUL/USDT": {"leverage": 5, "margin_mode": "cross"}}}), updated_ms=T0 + 2)
        world.engine.add_order({**order_row_open("EUL/USDT"), "ref_price": 1.25, "exchange_order_id": "88",
                                "exchange_status": "FILLED", "verify_result": "filled_confirmed"})
        world.engine.add_trade("EUL/USDT", "long", exit_ms=T0, entry_fee=0.01, exit_fee=0.02, fee=0.03,
                               fee_asset="USDT", funding=0.001, pnl_is_estimate=0, cost_note="actual")
        world.tick()
        page = await world.get("/watchlist")
        assert page["per_symbol_effective"] is True and isinstance(page["rules_refreshed_ms"], int)
        eul, zk = page["members"]
        assert (eul["notional_usdt"], eul["exchange_leverage"], eul["margin_mode"], eul["open_hold"]) == (
            "20", 5, "cross", None)
        assert (zk["notional_usdt"], zk["open_hold"]) == ("10", "qty_mismatch")
        symbols = {item["symbol"]: item for item in (await world.get("/engine/symbols"))["items"]}
        assert (symbols["EULUSDT"]["notional_usdt"], symbols["ZKUSDT"]["open_hold"]) == ("20", "qty_mismatch")
        system = (await world.get("/orders"))["system"][0]
        assert (system["ref_price"], system["exchange_order_id"], system["reason"], system["exchange_status"],
                system["verify_result"]) == ("1.25", "88", "signal", "FILLED", "filled_confirmed")
        trade = (await world.get("/trades"))["items"][0]
        assert (trade["fee_known"], trade["funding_known"], trade["cost_basis"], trade["funding"]) == (
            True, True, "actual", "0.001")
        items = {item["key"]: item for item in (await world.get("/config"))["items"]}
        assert items["trade_notional_by_symbol"]["kind"] == "symbol_amounts"
        assert items["trade_notional_by_symbol"]["effective"] == {"EULUSDT": "20"}
        assert items["engine_expected_margin_mode"]["effective"] is None
        state = await world.get("/state")
        assert state["engine"]["bridge"]["effective"]["trade_notional_by_symbol"] == {"EULUSDT": 20.0}


async def test_an_old_engine_ledger_gives_null_new_keys(tmp_path):
    async with engine_app(tmp_path, migrated=False) as world:
        world.engine.add_trade("EUL/USDT", "long", exit_ms=T0)
        world.engine.add_position("EUL/USDT", "long")
        world.tick()
        trade = (await world.get("/trades"))["items"][0]
        assert (trade["fee_known"], trade["funding_known"], trade["entry_fee"], trade["notional_usdt"]) == (
            False, False, None, None)
        position = (await world.get("/positions"))["items"][0]
        assert position["leverage"] is None and position["consistent"] is None
        page = await world.get("/watchlist")
        assert page["per_symbol_effective"] is False
        engine = (await world.get("/state"))["engine"]
        assert engine["capabilities"] is None and engine["open_holds"] is None and engine["ledger_ext"] is False


# ====================================================================== 形状错误


BAD_STATE = {
    "open_holds": json.dumps({"EUL/USDT": {"since_ms": None, "items": "foreign_order"}}),
    "stop_missing": json.dumps({"symbol": "EUL/USDT"}),
    "exchange_orders": json.dumps({"read_ok": True, "foreign": 5}),
    "account_config": json.dumps({"status": "ok", "symbols": ["EUL/USDT"]}),
}
ENDPOINTS = ("/state", "/positions", "/watchlist", "/engine/symbols", "/orders", "/trades")


def strip_volatile(body: Any) -> Any:
    if isinstance(body, dict):
        return {k: strip_volatile(v) for k, v in body.items()
                if k not in ("time_ms", "heartbeat_ms", "heartbeat_age_ms", "as_of_ms", "reauth_valid_until_ms",
                             "last_frame_ms")}
    if isinstance(body, list):
        return [strip_volatile(v) for v in body]
    return body


async def test_bad_shapes_never_break_an_endpoint(tmp_path):
    async with engine_app(tmp_path) as world:
        world.engine.add_position("EUL/USDT", "long", liquidation_price="x", exchange_qty="lots")
        world.engine.add_trade("EUL/USDT", "long", exit_ms=T0, entry_fee="abc", funding="n/a")
        world.engine.add_order({**order_row_open("EUL/USDT"), "ref_price": "abc"})
        world.engine.set_state("capabilities", CAPS, updated_ms=T0 + 1)
        world.tick()
        clean = {path: strip_volatile(await world.get(path)) for path in ENDPOINTS}
        for key, value in BAD_STATE.items():
            world.engine.set_state(key, value, updated_ms=T0 + 2)
        world.tick()
        damaged = {path: strip_volatile(await world.get(path)) for path in ENDPOINTS}
        engine = damaged["/state"]["engine"]
        assert engine["open_holds"] == [] and engine["stop_missing"] is None
        assert engine["exchange_orders"] is None and engine["account_config"] is None
        assert damaged["/state"]["allowed"] == clean["/state"]["allowed"]
        for key in [k for k in clean["/state"] if k != "engine"]:
            assert damaged["/state"][key] == clean["/state"][key], key
        for key in list(clean["/state"]["engine"])[:24]:
            assert damaged["/state"]["engine"][key] == clean["/state"]["engine"][key], key
        for path in ENDPOINTS[1:]:
            assert damaged[path] == clean[path] or path == "/watchlist", path
        assert damaged["/watchlist"]["members"][0]["exchange_leverage"] is None
        position = damaged["/positions"]["items"][0]
        assert position["liquidation_price"] is None and position["exchange_qty"] is None
        trade = damaged["/trades"]["items"][0]
        assert trade["entry_fee"] is None and trade["funding"] is None and trade["funding_known"] is True
        assert damaged["/orders"]["system"][0]["ref_price"] is None

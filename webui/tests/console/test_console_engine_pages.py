"""引擎模式的各页（P4 接口约定 §6.4、§6.5，§9.1 C2；TV-40）：12 个页面在引擎模式的 /state 下都能打开并显示引擎数据；
持仓页没有任何接管类按钮；投资人登录时「启动」「切换模型」被禁用且原因是内核原文、设置页清单二的输入框被禁用；
设置页「真实模式确认」先重输口令、可空项「清空」提交 null；K 线页 30m 的图落后时有提示（C1-R5）；任务页详情和刷新（N6-3）。
末尾是页面用到的 ``engineviews`` 小函数和 §13.0 N6 第 7 点的空值先后（纯逻辑）。

页面跑在 NiceGUI 的用户模拟里（无浏览器、无网络），内核换成 ``console_kit`` 的假客户端。
"""
from __future__ import annotations

import asyncio
from datetime import timezone

from console_kit import (START_MS, EngineFakeKernelClient, make_engine_state, make_position, make_trade, make_trades,
                         make_watchlist)
from ui_kit import running_console

from dmr_console import engineviews as EV
from dmr_console.fmt import DASH

UTC = timezone.utc
ENGINE_HEALTH = {"status": "ok", "env": "engine", "version": "0.1.0", "time_ms": START_MS}
SEAT_MINE = {"holder_session_id": "sess-1", "holder_operator": "admin", "lease_until_ms": None, "mine": True}
ALL_OPS = ("start", "stop", "switch", "switch_confirm", "switch_cancel", "partial_close", "close_one", "close_all", "abort")
ROLE_REFUSAL = "需要项目总开发师账号"
HALF_HOUR = 1_800_000


def allowed_all(**over: dict) -> dict:
    table = {k: {"allowed": True, "reason": "", "needs_live_read": False, "note": ""} for k in ALL_OPS}
    table.update(over)
    return table


# ------------------------------------------------------------------ 引擎模式的假数据

POSITIONS = [
    make_position(id=1, origin_note="引擎 short 程序 · 周期 30m/2h"),
    make_position(id=2, symbol="ETHUSDT", ownership="takeover", stop_price=None, protection_state="none",
                  origin_note="引擎接管 · 周期 30m/2h"),
]
EXTERNAL = [make_position(id=9, symbol="SOLUSDT", side="SHORT", status="pending", ownership="none", pending_reason="unknown_origin",
                          protection_state="none", stop_price=None, origin_note="账户里有、引擎没有记录")]


def symbol_item(symbol: str = "BTCUSDT", **last) -> dict:
    base_last = {"cycle_id": 41, "program": "short", "timeframe": "30m", "timeframe_long": "2h", "started_ms": START_MS - 120_000,
                 "fetch_delay_ms": 1_250, "duration_ms": 340, "prev_dmr": -0.00012, "dmr": 0.000345678, "long_dmr": 0.0021,
                 "long_trend": "BULLISH", "signal": "LONG", "source": "cross", "action": "open", "permit": "granted",
                 "permit_reason": None, "error": None}
    base_last.update(last)
    return {"symbol": symbol, "in_list": True, "first_selected_ms": START_MS - 7_200_000, "direction": "LONG", "score": "8",
            "held": False, "position": None, "last": base_last}


SYMBOLS = {"cycle": {"cycle_id": 41, "timeframe": "30m", "finished_ms": START_MS - 108_000, "duration_ms": 12_000, "symbols": 2,
                     "ok": 2, "errors": 0, "skipped": 0, "opens": 1, "closes": 0, "settings_version": 7},
           "items": [symbol_item("BTCUSDT"), symbol_item("ETHUSDT", action="none", permit="denied", permit_reason="no_slot")],
           "engine": {"link": "ok"}}
DETAIL = {"symbol": "BTCUSDT", "engine": {"link": "ok"},
          "cycles": [{"cycle_id": 41, "started_ms": START_MS, "signal": "SHORT", "source": "correction", "action": "none",
                      "permit": "denied", "permit_reason": "gate_closed"}],
          "orders": [{"kind": "open", "symbol": "BTCUSDT", "position_side": "LONG", "state": "FILLED", "raw_status": "dry",
                      "sent_ms": START_MS}],
          "gate_events": [{"id": 1, "ts_ms": START_MS, "cycle_id": 41, "reason": "leverage_cap", "symbol": "BTCUSDT",
                           "detail": "总杠杆 10.2 / 10"}]}
ORDERS = {"system": [
    {"client_order_id": "c-1", "symbol": "BTCUSDT", "side": "BUY", "position_side": "LONG", "kind": "open", "qty": "0.010",
     "avg_price": "60000", "trigger_price": None, "state": "FILLED", "raw_status": "ok", "sent_ms": START_MS},
    {"client_order_id": None, "symbol": None, "side": None, "position_side": None, "kind": "stop_cancel", "qty": None,
     "avg_price": None, "trigger_price": None, "state": "CANCELLED", "raw_status": "dry", "sent_ms": START_MS - 1_000},
], "exchange_open": [], "exchange_algo": [{"algo_id": 9988, "symbol": "BTCUSDT", "position_side": "LONG", "trigger_price": "58000",
                                          "qty": "0.010", "updated_ms": START_MS}], "snapshot_ms": START_MS}
FILLS = {"items": [{"id": 1, "exchange_trade_id": 555, "exchange_order_id": "o-9", "symbol": "BTCUSDT", "side": "SELL",
                    "position_side": "LONG", "qty": "0.010", "price": "61000", "fee": "0.0244", "fee_asset": "USDT",
                    "realized_pnl": "10", "ts_ms": START_MS}], "engine": {"link": "ok"}}
WATCHLIST = make_watchlist(members=[
    {"symbol": "BTCUSDT", "direction": "LONG", "score": "8.5", "first_selected_ms": START_MS - 7_200_000, "held": True,
     "avoid_reason": None},
    {"symbol": "ETHUSDT", "direction": "LONG", "score": "9.1", "first_selected_ms": START_MS - 3_600_000, "held": False,
     "avoid_reason": "no_slot"},
])
TRADES = make_trades(make_trade(id=7, net_pnl="9.4", pnl_is_estimate=True, exit_reason="unknown", engine_exit_reason="signal_exit"),
                     make_trade(id=8, net_pnl="-2.5", pnl_is_estimate=False))


def config_item(key, value, *, group="交易", editable_by=("developer",), effective=None, nullable=False, **kw):
    item = {"key": key, "label": key, "group": group, "value": value, "default": value, "min": None, "max": None, "unit": "",
            "apply": "引擎下一轮起生效", "affects_existing": False, "choices": None, "note": "", "required_for_live": False,
            "editable": True, "engine_used": True, "editable_by": list(editable_by), "nullable": nullable,
            "engine_only": False, "effective": effective}
    item.update(kw)
    return item


CONFIG = [
    config_item("trade_notional_usdt", "10", editable_by=("developer", "investor"), effective="10"),
    config_item("leverage", 5, engine_used=False),
    config_item("timeframe_short", "30m", choices=["15m", "30m", "1h"], effective="15m"),
    config_item("engine_capital_usdt", None, group="引擎", editable_by=("developer", "investor"), nullable=True),
    config_item("engine_live_confirm", False, group="引擎", effective=False),
]


def candles_30m(n: int = 6, *, last_open: int | None = None, dmr: bool = True) -> dict:
    """n 根 30m K 线，最新一根开盘于 ``last_open``（缺省是当前这一根）。"""
    newest = last_open if last_open is not None else (START_MS // HALF_HOUR) * HALF_HOUR
    times = [newest - (n - 1 - i) * HALF_HOUR for i in range(n)]
    return {"candles": [[t, "100", "105", "95", "102", "10"] for t in times],
            "dmr": [[t, (str(0.0001 * i) if dmr else None)] for i, t in enumerate(times)], "dmr_source": "engine",
            "trades": [], "stops": []}


def engine_api(state: dict | None = None) -> EngineFakeKernelClient:
    api = EngineFakeKernelClient()
    api.set("health", ENGINE_HEALTH)
    api.set("state", state if state is not None else make_engine_state(seat=SEAT_MINE, allowed=allowed_all()))
    api.set("positions", POSITIONS)
    api.set("positions_external", EXTERNAL)
    api.set("orders", ORDERS)
    api.set("engine_symbols", SYMBOLS)
    api.set("engine_symbol", DETAIL)
    api.set("engine_fills", FILLS)
    api.set("watchlist", WATCHLIST)
    api.set("trades", TRADES)
    api.set("config", CONFIG)
    api.set("candles", lambda _token, **query: candles_30m())
    return api


async def login_engine(h) -> None:
    await h.login()
    await h.wait_until(lambda: h.has("chip-engine_mode") and h.text("chip-engine_mode") == "演练", "引擎模式的外壳")


def grid_rows(h, marker: str) -> list[dict]:
    return h.element(marker).options["rowData"]


# ------------------------------------------------------------------ TV-40：12 个页面

async def test_tv40_every_page_opens_in_engine_mode_and_shows_engine_data():
    api = engine_api()
    async with running_console(api) as h:
        await login_engine(h)
        # /：总杠杆、当日开仓、已用名额、引擎状态、最近一轮
        await h.wait_until(lambda: h.text("ov-kpi-leverage-value") == "0.85", "总览的总杠杆卡")
        assert h.text("ov-kpi-leverage-sub") == "上限 10.00 倍"
        assert (h.text("ov-kpi-opens_today-value"), h.text("ov-kpi-opens_today-sub")) == ("3", "当日拦截 2 次")
        assert h.text("ov-kpi-slots-value") == "2 / 30" and h.text("ov-kpi-engine-value") == "演练"
        assert not h.has("ov-kpi-daily") and not h.has("ov-kpi-usage")  # 「日亏损余量」「资金利用率」换掉了
        assert h.text("ov-engine-risk-note") == (
            "日亏损、回撤、连续亏损限额：未启用（原策略 KB-01）。账户级的限制是总杠杆和名额；系统保护只拦新开仓，不平仓、不撤单")

        await h.goto("/positions", "group-strategy")
        await h.wait_until(lambda: h.has("grid-strategy"), "策略开仓的表")
        assert h.text("group-title-strategy") == "策略开仓（1）"
        strategy = grid_rows(h, "grid-strategy")[0]
        assert (strategy["symbol"], strategy["protection"], strategy["note"]) == ("BTCUSDT", "止损单已挂", "引擎 short 程序 · 周期 30m/2h")
        await h.wait_until(lambda: h.has("grid-takeover"), "接管的表")
        takeover = grid_rows(h, "grid-takeover")[0]
        assert (takeover["symbol"], takeover["protection"], takeover["stop"]) == ("ETHUSDT", "未挂", "未挂（开仓满 6 根 K 线后才挂）")
        assert [r["symbol"] for r in grid_rows(h, "grid-untracked")] == ["SOLUSDT"]
        assert h.text("pos-kpi-engine_positions-value") == "2" and h.text("pos-kpi-no_stop-value") == "1"

        await h.goto("/risk", "rk-engine-blocks")
        await h.wait_until(lambda: h.has("rk-engine-leverage-value-0"), "风险中心的总杠杆块")
        assert h.text("rk-engine-leverage-value-0") == "0.85 / 10.00 倍"
        assert [h.text(f"rk-engine-slots-value-{i}") for i in range(3)] == ["2 / 30", "3", "2"]
        assert h.text("rk-engine-footer") == (
            "日亏损、回撤、连续亏损限额：未启用（原策略 KB-01）。账户级的限制是总杠杆和名额；系统保护只拦新开仓，不平仓、不撤单")

        await h.goto("/orders", "orders-table")
        await h.wait_until(lambda: len(h.rows_of_table("orders-table")) == 2, "下单记录")
        first, second = h.rows_of_table("orders-table")
        assert (first["order_id"], first["mode"], first["kind"], first["result"]) == ("c-1", "真实", "开仓", "已执行")
        assert (second["symbol"], second["side"], second["qty"], second["mode"]) == (DASH, DASH, DASH, "演练")
        assert [r["algo_id"] for r in h.rows_of_table("orders-algo-table")] == ["9988"]
        assert [c["label"] for c in h.element("orders-table").columns][8] == "客户端订单号"  # N6 第 2 点
        assert not h.has("fills-table")  # 成交页签还没打开
        h.click("orders-tab-fills")
        await h.wait_until(lambda: h.has("fills-note"), "切到成交页签")
        assert h.text("fills-note") == "演练模式不查成交；真实模式下引擎在下单后的下一轮补记"
        await h.wait_until(lambda: len(h.element("fills-table").rows) == 1, "成交")
        assert h.element("fills-table").rows[0]["order_id"] == "o-9"

        await h.goto("/tasks", "tasks-table")
        await h.wait_until(lambda: len(h.rows_of_table("tasks-table")) == 2, "任务表")
        rows = h.rows_of_table("tasks-table")
        assert [r["symbol"] for r in rows] == ["BTCUSDT", "ETHUSDT"]
        assert (rows[0]["signal"], rows[0]["action"]) == ("做多 · 过零", "开仓")
        assert rows[1]["action"] == "无：没有空余名额"
        assert h.text("tasks-summary").startswith("最近一轮 2025-10-09 15:51:32 · 周期 30m")

        await h.goto("/strategy", "strategy-engine-params")
        await h.wait_until(lambda: h.text("strategy-engine-param-timeframe_short") == "30m", "当前参数")
        assert h.text("strategy-engine-param-timeframe_long") == "2h"
        assert h.text("strategy-engine-param-trade_notional_usdt") == "10.0 USDT"  # settings.json 里是浮点 10.0
        assert h.text("strategy-engine-param-dmr_periods") == "长周期用 DMR 6（判断趋势），短周期用 DMR 12（出信号）"
        assert h.text("strategy-engine-param-correction_threshold") == "0.0005"
        await h.wait_until(lambda: h.text("strategy-model-m1-desc") == "对名单里的币按原策略的 DMR 信号自动开仓、止损、平仓",
                           "模型卡换成 bit/ 的模型")
        assert h.text("strategy-model-m3-desc") == "引擎模式不支持"

        await h.goto("/kline", "kline-tf")
        assert h.element("kline-tf").options == {"30m": "短周期 30m", "2h": "长周期 2h"}
        assert h.element("kline-tf").value == "30m"
        await h.wait_until(lambda: any(n == "candles" and k.get("tf") == "30m" for (n, _, k) in api.calls), "按短周期拉 K 线")

        await h.goto("/watchlist", "watchlist-members")
        await h.wait_until(lambda: h.has("watchlist-grid"), "名单表")
        members = grid_rows(h, "watchlist-grid")
        assert [(m["symbol"], m["avoid"]) for m in members] == [("BTCUSDT", "无"), ("ETHUSDT", "没有空余名额")]
        fields = [c["field"] for c in h.element("watchlist-grid").options["columnDefs"]]
        assert fields.index("first_selected") < fields.index("score")
        assert h.element("watchlist-grid").options["columnDefs"][fields.index("avoid")]["headerName"] == "没开仓的原因"

        await h.goto("/trades", "trades-estimate-note")
        assert h.text("trades-estimate-note") == EV.TRADES_ESTIMATE_NOTE
        await h.wait_until(lambda: h.has("trades-grid"), "逐笔表")
        trades = {r["id"]: r for r in grid_rows(h, "trades-grid")}
        assert trades[7]["net"].endswith("（估）") and trades[7]["exit_reason"] == "signal_exit"
        assert not trades[8]["net"].endswith("（估）")
        assert trades[7]["net_shown_sign"] == 1  # 带「（估）」的行照样按正负着色

        await h.goto("/stats", "stats-toolbar")
        assert h.has("chip-engine_mode")  # 沿用的页面也在引擎模式的外壳里
        await h.goto("/oplog", "oplog-count")
        assert h.has("chip-engine_mode")

        await h.goto("/settings", "cfg-list")
        await h.wait_until(lambda: h.has("cfg-group-0-title"), "设置分组")
        assert h.text("cfg-group-0-title") == "引擎（2）"  # 「引擎」一组排最前
        assert not h.has("cfg-row-leverage")  # 引擎不用的项不显示
        assert h.text("cfg-effective-trade_notional_usdt") == "已写给引擎的值：10"
        assert h.text("cfg-effective-timeframe_short") == "已写给引擎的值：15m（和现值不同，引擎还没用上）"
        assert "dmr-eng-differs" in h.element("cfg-row-timeframe_short").classes
        assert "dmr-eng-differs" not in h.element("cfg-row-trade_notional_usdt").classes
        assert h.text("cfg-editors-trade_notional_usdt") == "谁能改：项目总开发师、投资人"
        assert h.text("cfg-live-warning") == "不要把它当暂停开关：要暂停新开仓请按『停止』"


# ------------------------------------------------------------------ 持仓页：没有接管类按钮；第四组

async def test_positions_page_has_no_takeover_buttons_and_lists_unknown_ownership_as_a_fourth_group():
    api = engine_api()
    api.set("positions", [*POSITIONS, make_position(id=3, symbol="XRPUSDT", ownership="ai")])
    api.set("positions_external", [*EXTERNAL, make_position(id=10, symbol="DOGEUSDT", status="external", ownership="none")])
    async with running_console(api) as h:
        await login_engine(h)
        await h.goto("/positions", "group-strategy")
        await h.wait_until(lambda: h.has("grid-other") and h.has("btn-partial-3"), "第四组和它的按钮")
        assert h.text("group-title-other") == "其他引擎持仓（1）"
        assert [r["symbol"] for r in grid_rows(h, "grid-untracked")] == ["SOLUSDT", "DOGEUSDT"]
        assert [c["field"] for c in h.element("grid-other").options["columnDefs"]][-1] == "note"  # 来源备注一列
        for pid in (1, 2, 3):
            assert h.has(f"btn-partial-{pid}") and h.has(f"btn-closeone-{pid}")
        for pid in (9, 10):  # 账户里有、引擎没有记录：没有任何按钮
            assert not h.has(f"btn-partial-{pid}") and not h.has(f"btn-closeone-{pid}")
        for marker in ("takeover", "ignore", "restore", "canceltakeover", "handstop"):
            for pid in (1, 2, 3, 9, 10):
                assert not h.has(f"btn-{marker}-{pid}"), (marker, pid)
        assert not h.has("takeoverops-empty") and not h.has("pos-section-takeover")


# ------------------------------------------------------------------ 投资人

async def test_investor_sees_start_and_switch_disabled_with_the_kernel_reason_and_list_two_inputs_disabled():
    refused = {"allowed": False, "reason": ROLE_REFUSAL, "needs_live_read": False, "note": ""}
    state = make_engine_state(seat=SEAT_MINE, allowed=allowed_all(start=refused, switch=refused),
                              me={"operator": "inv1", "role": "investor", "role_label": "投资人", "role_stored": "investor"})
    api = engine_api(state)
    async with running_console(api) as h:
        await login_engine(h)
        await h.wait_until(lambda: h.text("reason-start") == ROLE_REFUSAL, "启动的禁用原因是内核原文")
        assert not h.enabled("btn-start") and not h.enabled("btn-switch")
        assert h.text("reason-switch") == ROLE_REFUSAL
        assert h.enabled("btn-stop") and h.enabled("btn-close_all") and h.enabled("btn-partial_close")  # 停止、平仓不受角色限制
        await h.goto("/settings", "cfg-list")
        await h.wait_until(lambda: h.has("cfg-input-timeframe_short"), "设置项")
        assert not h.enabled("cfg-input-timeframe_short") and not h.enabled("btn-save-timeframe_short")
        assert h.text("cfg-readonly-timeframe_short") == "只有项目总开发师能改"
        assert not h.enabled("cfg-input-engine_live_confirm")
        await h.wait_until(lambda: h.enabled("btn-save-trade_notional_usdt"), "清单一的项投资人可改")
        assert h.enabled("cfg-input-trade_notional_usdt")
        assert not h.has("cfg-readonly-trade_notional_usdt")


# ------------------------------------------------------------------ 设置页：真实模式确认、清空

async def open_settings(h) -> None:
    await login_engine(h)
    await h.goto("/settings", "cfg-list")
    await h.wait_until(lambda: h.has("btn-save-engine_live_confirm") and h.enabled("btn-save-engine_live_confirm"), "可保存")


async def test_live_confirm_from_no_to_yes_asks_for_the_password_first_then_submits_true():
    api = engine_api()
    api.set("POST /auth/reauth", {"op_id": None, "status": "succeeded", "result": {"reauth_valid_until_ms": START_MS + 300_000}})
    async with running_console(api) as h:
        await open_settings(h)
        h.element("cfg-input-engine_live_confirm").set_value(True)
        h.click("btn-save-engine_live_confirm")
        await h.wait_until(lambda: h.has("cfg-reauth-password"), "口令框")
        assert api.puts_to("engine_live_confirm") == []  # 口令确认之前不提交
        h.type("cfg-reauth-password", "pw-admin")
        h.element("cfg-reauth-ack").set_value(True)  # 第二阶段 C-2 第 5 条：先勾「我已知晓」（§10 R-21 ①）
        h.click("cfg-reauth-confirm")
        await h.wait_until(lambda: api.puts_to("engine_live_confirm"), "口令通过后提交")
        assert api.posts_to("/auth/reauth") == [{"password": "pw-admin"}]
        assert api.puts_to("engine_live_confirm")[0]["value"] is True
        await h.wait_text("cfg-msg-engine_live_confirm", "已保存：立即生效")


async def test_live_confirm_reauth_cancel_or_wrong_password_submits_nothing():
    from dmr_console.client import KernelError

    api = engine_api()
    api.set("POST /auth/reauth", KernelError(401, "bad_credentials", "口令错误"))
    async with running_console(api) as h:
        await open_settings(h)
        h.element("cfg-input-engine_live_confirm").set_value(True)
        h.click("btn-save-engine_live_confirm")
        await h.wait_until(lambda: h.has("cfg-reauth-password"), "口令框")
        h.type("cfg-reauth-password", "wrong")
        h.element("cfg-reauth-ack").set_value(True)  # 第二阶段 C-2 第 5 条：先勾「我已知晓」（§10 R-21 ①）
        h.click("cfg-reauth-confirm")
        await h.wait_until(lambda: h.text("cfg-reauth-message") != "", "口令错误的提示")
        assert "口令错误" in h.text("cfg-reauth-message")
        h.click("cfg-reauth-cancel")
        await h.wait_text("cfg-msg-engine_live_confirm", "没有提交：需要先重新输入口令")
        assert api.puts_to("engine_live_confirm") == []


async def test_live_confirm_from_yes_to_no_needs_no_password_and_nullable_clear_submits_null():
    api = engine_api()
    api.set("config", [*CONFIG[:4], config_item("engine_live_confirm", True, group="引擎", effective=True)])
    async with running_console(api) as h:
        await open_settings(h)
        h.element("cfg-input-engine_live_confirm").set_value(False)
        h.click("btn-save-engine_live_confirm")
        await h.wait_until(lambda: api.puts_to("engine_live_confirm"), "直接提交")
        assert api.puts_to("engine_live_confirm")[0]["value"] is False and api.posts_to("/auth/reauth") == []
        assert not h.has("cfg-reauth-password")
        await h.wait_until(lambda: h.enabled("btn-clear-engine_capital_usdt"), "「清空」可点")
        assert not h.has("btn-clear-trade_notional_usdt")  # 只有可空项有「清空」
        h.click("btn-clear-engine_capital_usdt")
        await h.wait_until(lambda: h.has("cfg-confirm-submit"), "确认框")  # 第二阶段 C-2 第 4 条（§10 R-21 ①）
        h.click("cfg-confirm-submit")
        await h.wait_until(lambda: api.puts_to("engine_capital_usdt"), "提交清空")
        assert api.puts_to("engine_capital_usdt")[0]["value"] is None


# ------------------------------------------------------------------ K 线页（C1-R5）、任务页（N6-3）、名单页

async def test_kline_30m_chart_that_fell_behind_shows_the_stale_notice_and_null_dmr_note():
    api = engine_api()
    stale_open = (START_MS // HALF_HOUR) * HALF_HOUR - 6 * HALF_HOUR  # 最新一根是 3 小时前的：30m 的图落后了
    api.set("candles", lambda _token, **query: candles_30m(last_open=stale_open, dmr=False))
    async with running_console(api) as h:
        await login_engine(h)
        await h.goto("/kline", "kline-tf")
        await h.wait_until(lambda: h.has("kline-stale"), "落后提示出现")
        assert h.text("kline-stale") == "K 线数据截至 2025-10-09 12:30 这一根，之后没有取到新的 K 线；图上不是最新行情。"
        await h.wait_until(lambda: h.has("kline-no-dmr"), "DMR 全空的说明")
        assert h.text("kline-no-dmr") == "引擎还没有这个币在这个周期上的记录"


async def test_kline_30m_chart_that_is_current_has_no_stale_notice():
    api = engine_api()
    async with running_console(api) as h:
        await login_engine(h)
        await h.goto("/kline", "kline-tf")
        await h.wait_until(lambda: any(n == "candles" for (n, _, _) in api.calls), "拉了 K 线")
        await asyncio.sleep(0.3)
        assert not h.has("kline-stale") and not h.has("kline-no-dmr")


async def test_tasks_detail_is_fetched_when_a_symbol_is_picked_and_state_changes_refetch_the_table():
    api = engine_api()
    async with running_console(api) as h:
        await login_engine(h)
        await h.goto("/tasks", "tasks-table")
        await h.wait_until(lambda: len(h.rows_of_table("tasks-table")) == 2, "任务表")
        h.element("tasks-symbol").set_value("BTCUSDT")
        await h.wait_until(lambda: h.has("tasks-detail-title") and h.text("tasks-detail-title") == "BTCUSDT", "详情")
        assert any(n == "engine_symbol" and a[1] == "BTCUSDT" and k == {"cycles": 20} for (n, a, k) in api.calls)
        assert h.rows_of_table("tasks-detail-cycles")[0]["action"] == "无：开仓闸已停止"
        assert h.rows_of_table("tasks-detail-gates")[0]["reason"] == "总杠杆到上限"
        assert h.rows_of_table("tasks-detail-orders")[0]["mode"] == "演练"
        # 时钟不动（轮询都不到期），只让总状态、持仓的版本号变：重拉只会来自「盯着版本号」这一条（N6-3）
        controller = h.console.service.controller_for(h.browser_id())
        for part in ("state", "positions"):
            before = len(api.calls_of("engine_symbols"))
            controller.versions[part] += 1
            await h.wait_until(lambda: len(api.calls_of("engine_symbols")) > before, f"{part} 变了就重拉任务表")


async def test_watchlist_shows_a_dash_for_held_when_the_engine_ledger_is_missing():
    state = make_engine_state(seat=SEAT_MINE, allowed=allowed_all(), engine={"link": "missing", "reason": "账本不存在"})
    async with running_console(engine_api(state)) as h:
        await h.login()
        await h.wait_until(lambda: h.has("chip-engine_mode"), "引擎模式的外壳")
        await h.goto("/watchlist", "watchlist-members")
        await h.wait_until(lambda: h.has("watchlist-grid"), "名单表")
        assert [m["held"] for m in grid_rows(h, "watchlist-grid")] == [DASH, DASH]


# ------------------------------------------------------------------ 页面用到的 engineviews 小函数（纯逻辑）

def test_n6_leverage_blocked_wins_over_unknown_leverage():
    from dmr_console.link import LinkStatus

    state = make_engine_state(limits={"leverage": None}, engine={"leverage_blocked": True})

    bar = EV.build_engine_status_bar(state, LinkStatus(last_ok_ms=START_MS), now_ms=START_MS, fetched_ms=START_MS, tz=UTC)
    chips = {c.key: c for c in bar.chips}
    assert (chips["leverage"].text, chips["leverage"].tone, chips["leverage"].detail) == ("— / 10.00 倍", "danger", "正在拦截新开仓")
    cards = {c.key: c for c in EV.overview_cards(state, now_ms=START_MS, tz=UTC)}
    assert (cards["leverage"].value, cards["leverage"].sub, cards["leverage"].tone) == (DASH, "正在拦截新开仓", "danger")
    # 没在拦截时照旧显示「未知 · 引擎还没有算过」
    calm = make_engine_state(limits={"leverage": None}, engine={"leverage_blocked": False})
    calm_chips = {c.key: c for c in EV.build_engine_status_bar(calm, LinkStatus(last_ok_ms=START_MS), now_ms=START_MS,
                                                                fetched_ms=START_MS, tz=UTC).chips}
    assert (calm_chips["leverage"].text, calm_chips["leverage"].tone, calm_chips["leverage"].detail) == (
        "未知", "unknown", "引擎还没有算过")


def test_n6_selfcheck_failed_without_names_says_failed_without_a_count():
    from dmr_console.link import LinkStatus

    state = make_engine_state(engine={"selfcheck": {"ok": False, "failed": [], "items": {}}})
    chips = {c.key: c for c in EV.build_engine_status_bar(state, LinkStatus(last_ok_ms=START_MS), now_ms=START_MS,
                                                           fetched_ms=START_MS, tz=UTC).chips}
    assert (chips["engine_selfcheck"].text, chips["engine_selfcheck"].tone, chips["engine_selfcheck"].detail) == (
        "自检没过", "danger", "")


def test_n6_lost_banner_uses_heartbeat_age_when_the_heartbeat_time_is_missing():
    state = make_engine_state(engine={"link": "lost", "heartbeat_ms": None, "heartbeat_age_ms": 42_500})
    lost = [b for b in EV.engine_banners(state, START_MS, tz=UTC) if b.key == "engine_lost"][0]
    assert lost.detail == "最后心跳 42 秒前"
    nothing = make_engine_state(engine={"link": "lost", "heartbeat_ms": None, "heartbeat_age_ms": None})
    assert [b.detail for b in EV.engine_banners(nothing, START_MS) if b.key == "engine_lost"] == ["没有心跳记录"]


def test_n6_watchlist_does_not_clip_unknown_reasons_but_the_task_page_still_does():
    long_text = "engine said: " + "x" * 120
    data = make_watchlist(members=[{"symbol": "BTCUSDT", "direction": "LONG", "score": "8", "first_selected_ms": START_MS,
                                    "held": False, "avoid_reason": long_text}])
    assert EV.watchlist_rows(data, make_engine_state(), tz=UTC)[0]["avoid"] == long_text
    assert EV.avoid_text(long_text) == long_text[:80] + "…"
    assert EV.action_text({"action": "skipped", "error": long_text}) == "本轮跳过：" + long_text[:80] + "…"


def test_setting_texts_and_role_blocked():
    rows = {r.key: r for g in EV.engine_config_groups(CONFIG, role="investor") for r in g.rows}
    assert EV.setting_texts(rows["timeframe_short"]) == ("已写给引擎的值：15m（和现值不同，引擎还没用上）", "谁能改：项目总开发师")
    assert EV.setting_texts(rows["engine_capital_usdt"]) == ("已写给引擎的值：—", "谁能改：项目总开发师、投资人")
    assert EV.role_blocked(rows["timeframe_short"], "investor") is True
    assert EV.role_blocked(rows["trade_notional_usdt"], "investor") is False
    assert EV.role_blocked(rows["timeframe_short"], "developer") is False


def test_engine_trade_grid_keeps_the_sign_colour_of_estimated_rows_and_the_columns():
    from dmr_console.components import grids as G

    rows = EV.trade_rows(TRADES, tz=UTC)
    options = EV.engine_trade_grid_options(rows)
    assert [r["net_shown_sign"] for r in options["rowData"]] == [1, -1]
    assert [c["field"] for c in options["columnDefs"]] == [c["field"] for c in G.trade_grid_options(rows)["columnDefs"]]
    negative = EV.trade_rows(make_trades(make_trade(net_pnl="-3", pnl_is_estimate=None)), tz=UTC)
    assert negative[0]["net"].endswith("（估）")
    assert EV.engine_trade_grid_options(negative)["rowData"][0]["net_shown_sign"] == -1


def test_order_columns_name_the_client_order_id():
    assert dict(EV.ORDER_COLUMNS)["order_id"] == "客户端订单号"
    assert dict(EV.FILL_COLUMNS)["order_id"] == "交易所订单号"  # 成交的订单号确实是交易所给的


# ------------------------------------------------------------------ 修补轮 FR-C：P4 §13.0 N12 / N8
# 设置页显示 PUT /config 答复里的 warnings（EV.result_warnings，内核原文，警示色）；答复里没有 warnings、或保存失败时不显示。
# 缺省模式的设置页不建这个元素（内核在缺省模式本来也不给 warnings；这里故意让假内核给，证明页面不看它）。

SETTINGS_NOT_WRITTEN = "设置已保存，但写给引擎的文件没有更新成功"  # 内核原文（dmr_kernel/api/routes_config.py 的 SETTINGS_NOT_WRITTEN）


def put_reply(key, old, new, *, warnings=None) -> dict:
    reply = {"key": key, "old": old, "new": new, "applies": "引擎下一轮起生效", "affects_existing": False}
    if warnings is not None:
        reply["warnings"] = warnings
    return reply


def markers_under(h, row_marker: str) -> list[str]:
    """一行卡片下面所有元素的标记（含隐藏的元素）。"""
    return [m for e in h.element(row_marker).descendants() for m in e._markers]  # noqa: SLF001


async def test_n8_save_shows_the_put_config_warnings_in_the_warning_colour_and_clears_them_on_the_next_save():
    from dmr_console.client import KernelError

    api = engine_api()
    replies = [put_reply("trade_notional_usdt", "10", "12", warnings=[SETTINGS_NOT_WRITTEN]),
               put_reply("trade_notional_usdt", "12", "13"),
               KernelError(422, "invalid", "单笔金额 不能小于 10")]
    api.set("PUT /config/trade_notional_usdt", lambda body: replies.pop(0))
    async with running_console(api) as h:
        await open_settings(h)
        await h.wait_until(lambda: h.enabled("btn-save-trade_notional_usdt"), "可保存")
        assert "cfg-warnings-trade_notional_usdt" in markers_under(h, "cfg-row-trade_notional_usdt")  # 引擎模式建了，起初隐藏
        assert not h.has("cfg-warnings-trade_notional_usdt")
        h.element("cfg-input-trade_notional_usdt").set_value("12")
        h.click("btn-save-trade_notional_usdt")
        await h.wait_until(lambda: h.has("cfg-confirm-submit"), "确认框")  # 第二阶段 C-2 第 4 条（§10 R-21 ①）
        h.click("cfg-confirm-submit")
        await h.wait_text("cfg-msg-trade_notional_usdt", "已保存：引擎下一轮起生效")
        await h.wait_until(lambda: h.has("cfg-warnings-trade_notional_usdt"), "警告出现")
        assert h.text("cfg-warnings-trade_notional_usdt") == SETTINGS_NOT_WRITTEN
        classes = h.element("cfg-warnings-trade_notional_usdt").classes
        assert "dmr-eng-note" in classes and "dmr-eng-note--warn" in classes  # 警示色（styles/engine.py 现成的规则）
        assert h.text("cfg-current-trade_notional_usdt") == "12"
        # 第二次保存：答复里没有 warnings → 警告收起
        h.element("cfg-input-trade_notional_usdt").set_value("13")
        h.click("btn-save-trade_notional_usdt")
        await h.wait_until(lambda: h.has("cfg-confirm-submit"), "确认框")  # 第二阶段 C-2 第 4 条（§10 R-21 ①）
        h.click("cfg-confirm-submit")
        await h.wait_until(lambda: h.text("cfg-current-trade_notional_usdt") == "13", "第二次保存成功")
        await h.wait_until(lambda: not h.has("cfg-warnings-trade_notional_usdt"), "警告收起")
        # 第三次：内核拒绝 → 显示内核原文，不显示警告
        h.element("cfg-input-trade_notional_usdt").set_value("5")
        h.click("btn-save-trade_notional_usdt")
        await h.wait_until(lambda: h.has("cfg-confirm-submit"), "确认框")  # 第二阶段 C-2 第 4 条（§10 R-21 ①）
        h.click("cfg-confirm-submit")
        await h.wait_until(lambda: "单笔金额 不能小于 10" in h.text("cfg-msg-trade_notional_usdt"), "内核拒绝")
        assert not h.has("cfg-warnings-trade_notional_usdt")
        assert [b["value"] for b in api.puts_to("trade_notional_usdt")] == ["12", "13", "5"]


async def test_n8_several_warnings_are_all_shown_and_the_clear_button_shows_them_too():
    api = engine_api()
    api.set("PUT /config/engine_capital_usdt",
            put_reply("engine_capital_usdt", "500", None, warnings=[SETTINGS_NOT_WRITTEN, "第二条警告", None, ""]))
    async with running_console(api) as h:
        await open_settings(h)
        await h.wait_until(lambda: h.enabled("btn-clear-engine_capital_usdt"), "「清空」可点")
        h.click("btn-clear-engine_capital_usdt")
        await h.wait_until(lambda: h.has("cfg-confirm-submit"), "确认框")  # 第二阶段 C-2 第 4 条（§10 R-21 ①）
        h.click("cfg-confirm-submit")
        await h.wait_until(lambda: h.has("cfg-warnings-engine_capital_usdt"), "警告出现")
        assert h.text("cfg-warnings-engine_capital_usdt") == SETTINGS_NOT_WRITTEN + "；第二条警告"  # 空值不列
        assert "dmr-eng-note--warn" in h.element("cfg-warnings-engine_capital_usdt").classes
        assert h.text("cfg-msg-engine_capital_usdt") == "已保存：引擎下一轮起生效"
        assert api.puts_to("engine_capital_usdt")[0]["value"] is None


async def test_n8_role_blocked_rows_have_no_warning_element():
    api = engine_api(make_engine_state(seat=SEAT_MINE, allowed=allowed_all(),
                                       me={"operator": "inv1", "role": "investor", "role_label": "投资人",
                                           "role_stored": "investor"}))
    async with running_console(api) as h:
        await login_engine(h)
        await h.goto("/settings", "cfg-list")
        await h.wait_until(lambda: h.has("cfg-row-timeframe_short") and h.has("cfg-readonly-timeframe_short"), "清单二置灰")
        assert "cfg-warnings-timeframe_short" not in markers_under(h, "cfg-row-timeframe_short")
        assert "cfg-warnings-trade_notional_usdt" in markers_under(h, "cfg-row-trade_notional_usdt")


async def test_n8_default_mode_settings_page_has_no_warning_element_even_if_the_reply_had_warnings():
    from console_kit import FakeKernelClient
    from test_console_pages_ops import ops_state
    from test_console_pages_takeover import cfg

    api = FakeKernelClient()
    api.set("state", ops_state(seat="mine", model={"active": "m2"}))
    api.set("config", [cfg("leverage", "资金", 5, label="杠杆", min=1, max=20)])
    api.set("PUT /config/leverage", {"key": "leverage", "old": 5, "new": 8, "applies": "立即生效", "affects_existing": False,
                                     "warnings": [SETTINGS_NOT_WRITTEN]})
    async with running_console(api) as h:
        await h.login()
        await h.goto("/settings", "settings-title")
        await h.wait_until(lambda: h.has("btn-save-leverage") and h.enabled("btn-save-leverage"), "可保存")
        h.element("cfg-input-leverage").set_value("8")
        h.click("btn-save-leverage")
        await h.wait_text("cfg-msg-leverage", "已保存：立即生效")
        assert not any(m.startswith("cfg-warnings-") for m in markers_under(h, "cfg-row-leverage"))
        assert SETTINGS_NOT_WRITTEN not in [e.text for e in h.element("cfg-row-leverage").descendants()
                                            if isinstance(getattr(e, "text", None), str)]


# ------------------------------------------------------------------ 修补轮二 FR2-C：X1 §11 V14 (7)
# FR-C-R1：保存在内核答复之前就返回（输入不合格、真实模式确认的口令框被取消）时，上一次保存留下的警告也收起，免得和这一次的提示
# 并排、让人以为是这一次的结果。FR-C-R4：只读的项（引擎模式下 editable 为假）不建警告行；清单重建之后警告收起。

async def test_fr2c_r1_input_problem_hides_the_previous_warnings():
    api = engine_api()
    api.set("PUT /config/trade_notional_usdt", put_reply("trade_notional_usdt", "10", "12", warnings=[SETTINGS_NOT_WRITTEN]))
    async with running_console(api) as h:
        await open_settings(h)
        await h.wait_until(lambda: h.enabled("btn-save-trade_notional_usdt"), "可保存")
        h.element("cfg-input-trade_notional_usdt").set_value("12")
        h.click("btn-save-trade_notional_usdt")
        await h.wait_until(lambda: h.has("cfg-confirm-submit"), "确认框")  # 第二阶段 C-2 第 4 条（§10 R-21 ①）
        h.click("cfg-confirm-submit")
        await h.wait_until(lambda: h.has("cfg-warnings-trade_notional_usdt"), "警告出现")
        assert h.text("cfg-warnings-trade_notional_usdt") == SETTINGS_NOT_WRITTEN
        h.element("cfg-input-trade_notional_usdt").set_value("abc")
        h.click("btn-save-trade_notional_usdt")
        await h.wait_text("cfg-msg-trade_notional_usdt", "trade_notional_usdt：需要数字")
        await h.wait_until(lambda: not h.has("cfg-warnings-trade_notional_usdt"), "警告收起")
        assert "cfg-warnings-trade_notional_usdt" in markers_under(h, "cfg-row-trade_notional_usdt")  # 元素还在，只是隐藏
        assert [b["value"] for b in api.puts_to("trade_notional_usdt")] == ["12"]  # 不合格的输入没有提交
        assert h.text("cfg-current-trade_notional_usdt") == "12"


async def test_fr2c_r1_reauth_cancel_hides_the_previous_warnings():
    api = engine_api()
    api.set("PUT /config/engine_live_confirm", put_reply("engine_live_confirm", False, False, warnings=[SETTINGS_NOT_WRITTEN]))
    async with running_console(api) as h:
        await open_settings(h)
        h.click("btn-save-engine_live_confirm")  # 否 → 否：不要口令，直接提交，答复带警告
        await h.wait_until(lambda: h.has("cfg-warnings-engine_live_confirm"), "警告出现")
        assert h.text("cfg-warnings-engine_live_confirm") == SETTINGS_NOT_WRITTEN
        assert api.posts_to("/auth/reauth") == []
        h.element("cfg-input-engine_live_confirm").set_value(True)
        h.click("btn-save-engine_live_confirm")
        await h.wait_until(lambda: h.has("cfg-reauth-cancel"), "口令框")
        h.click("cfg-reauth-cancel")
        await h.wait_text("cfg-msg-engine_live_confirm", "没有提交：需要先重新输入口令")
        await h.wait_until(lambda: not h.has("cfg-warnings-engine_live_confirm"), "警告收起")
        assert [b["value"] for b in api.puts_to("engine_live_confirm")] == [False]  # 取消之后没有再提交
        assert api.posts_to("/auth/reauth") == []


async def test_fr2c_r4_read_only_rows_have_no_warning_element():
    api = engine_api()
    api.set("config", [*CONFIG, config_item("m3_ai_tier", "off", editable_by=("developer", "investor"),
                                            requires_deploy_switch=True)])
    async with running_console(api) as h:
        await open_settings(h)
        await h.wait_until(lambda: h.has("cfg-row-m3_ai_tier") and h.has("cfg-readonly-m3_ai_tier"), "只读的项")
        assert h.text("cfg-readonly-m3_ai_tier") == "改档需要部署级开关"
        assert not h.has("btn-save-m3_ai_tier")
        assert "cfg-warnings-m3_ai_tier" not in markers_under(h, "cfg-row-m3_ai_tier")
        assert "cfg-warnings-trade_notional_usdt" in markers_under(h, "cfg-row-trade_notional_usdt")  # 可改的项有


async def test_fr2c_r4_warnings_are_gone_after_the_list_is_rebuilt():
    api = engine_api()
    api.set("PUT /config/trade_notional_usdt", put_reply("trade_notional_usdt", "10", "12", warnings=[SETTINGS_NOT_WRITTEN]))
    async with running_console(api) as h:
        await open_settings(h)
        await h.wait_until(lambda: h.enabled("btn-save-trade_notional_usdt"), "可保存")
        h.element("cfg-input-trade_notional_usdt").set_value("12")
        h.click("btn-save-trade_notional_usdt")
        await h.wait_until(lambda: h.has("cfg-confirm-submit"), "确认框")  # 第二阶段 C-2 第 4 条（§10 R-21 ①）
        h.click("cfg-confirm-submit")
        await h.wait_until(lambda: h.has("cfg-warnings-trade_notional_usdt"), "警告出现")
        old_id = h.element("cfg-row-trade_notional_usdt").id
        loads = len(api.calls_of("config"))
        h.click("btn-settings-refresh")
        await h.wait_until(lambda: len(api.calls_of("config")) > loads and h.has("cfg-row-trade_notional_usdt")
                           and h.element("cfg-row-trade_notional_usdt").id != old_id, "清单重建")
        assert "cfg-warnings-trade_notional_usdt" in markers_under(h, "cfg-row-trade_notional_usdt")  # 新建的一行，起初隐藏
        assert not h.has("cfg-warnings-trade_notional_usdt")
        assert h.text("cfg-msg-trade_notional_usdt") == ""

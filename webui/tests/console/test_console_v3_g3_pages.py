"""v3 W2-G3：持仓、操作日志与告警、选币名单三页的 v3 版面。

纯函数：挂单行与挂单表选项、指标块文字与语气、分区计数、告警级别计数与筛选、名单计数。
页面：建页不报错；既有 ``.mark`` 与中文文字都在；页头、指标块、分区跳转、面板；挂单拉取出错时保留数据并写明内核原因；
告警级别筛选只在页面里筛、失联时禁用、用了就记已读；英文界面下正文没有汉字（内核原文的元素与列除外）。

只新增用例；既有安全与语义断言（行内操作、启用规则、弹窗、失联禁用、加载更多）仍由原测试文件断言。
"""
from __future__ import annotations

import asyncio
import json
import re

from console_kit import START_MS, FakeKernelClient, lost, make_alert, make_oplog_item, make_position, make_watchlist
from dmr_console import prefs
from dmr_console.client import KernelError
from dmr_console.i18n import locale_scope
from dmr_console.pages import oplog as OP
from dmr_console.pages import positions as P
from dmr_console.pages import watchlist as W
from dmr_console.views import POSITION_GROUP_KEYS, group_positions
from test_console_pages_data import seeded_api
from ui_kit import running_console

CJK = re.compile(r"[　-〿㐀-䶿一-鿿＀-￯]")
EN = "en-US"


# ------------------------------------------------------------------ 挂单（纯函数）

def orders_snapshot() -> dict:
    return {
        "system": [],
        "exchange_open": [{"client_order_id": "c-open-1", "exchange_order_id": 9001, "symbol": "ETHUSDT", "side": "SELL",
                           "position_side": "SHORT", "order_type": "LIMIT", "qty": "0.500", "filled_qty": "0.100",
                           "avg_price": "0", "status": "partially_filled", "raw_status": "PARTIALLY_FILLED",
                           "close_position": False, "reduce_only": True, "updated_ms": START_MS - 5_000}],
        "exchange_algo": [
            {"client_algo_id": "", "algo_id": 77, "symbol": "BTCUSDT", "side": "SELL", "position_side": "LONG",
             "algo_type": "STOP_MARKET", "trigger_price": "58000.0", "working_type": "MARK_PRICE", "close_position": True,
             "qty": None, "raw_status": "NEW", "actual_order_id": None, "created_ms": START_MS - 9_000, "updated_ms": START_MS - 8_000},
            {"client_algo_id": "a-2", "algo_id": 78, "symbol": "ADAUSDT", "side": "BUY", "position_side": "SHORT",
             "algo_type": "TAKE_PROFIT_MARKET", "trigger_price": "0.31", "working_type": "CONTRACT_PRICE", "close_position": False,
             "qty": "120", "raw_status": "", "actual_order_id": None, "created_ms": START_MS - 9_000, "updated_ms": None},
        ],
        "snapshot_ms": START_MS - 2_000,
    }


def test_order_rows_put_conditional_orders_first_and_only_format_values():
    rows = P.order_rows(orders_snapshot())
    assert [(r["kind_code"], r["symbol"]) for r in rows] == [("algo", "ADAUSDT"), ("algo", "BTCUSDT"), ("open", "ETHUSDT")]
    ada, btc, eth = rows
    # 条件单「平掉整个仓」时内核不给数量：写「全部平仓」；交易所代码（类型、状态）原样；订单号缺客户端编号时用交易所编号
    assert btc["qty"] == "全部平仓" and btc["flags"] == "平仓" and btc["type"] == "STOP_MARKET" and btc["status"] == "NEW"
    assert btc["order_id"] == "77" and btc["trigger"] == "58000.0" and btc["working"] == "标记价" and btc["filled"] == "—"
    assert btc["position_side"] == "多 LONG" and btc["side"] == "卖出" and btc["kind"] == "条件单"
    assert ada["qty"] == "120" and ada["flags"] == "—" and ada["status"] == "—" and ada["order_id"] == "a-2"
    assert ada["working"] == "最新价" and ada["updated"] == "—"
    assert eth["kind"] == "普通挂单" and eth["qty"] == "0.500" and eth["filled"] == "0.100" and eth["flags"] == "只减仓"
    assert eth["status"] == "PARTIALLY_FILLED" and eth["order_id"] == "c-open-1" and eth["trigger"] == "—"


def test_order_rows_survive_bad_data_and_the_snapshot_text_names_the_time():
    assert P.order_rows(None) == [] and P.order_rows({"exchange_algo": "x", "exchange_open": [1, None, "y"]}) == []
    odd = P.order_rows({"exchange_open": [{"symbol": None, "side": "HOLD", "qty": "abc", "updated_ms": "soon"}]})
    # 不认识的代码按 labels.label_of 的惯例原样显示；数量照内核原文
    assert odd[0]["symbol"] == "—" and odd[0]["side"] == "HOLD" and odd[0]["qty"] == "abc" and odd[0]["updated"] == "—"
    assert P.snapshot_text(None) == "交易所挂单快照（普通挂单与条件单）"
    assert P.snapshot_text({"snapshot_ms": True}) == "交易所挂单快照（普通挂单与条件单）"
    assert P.snapshot_text(orders_snapshot()).startswith("交易所挂单快照 · 20")


def test_the_order_grid_has_no_script_keys_and_is_english_in_english():
    options = P.order_grid_options(P.order_rows(orders_snapshot()))
    assert not [key for column in options["columnDefs"] for key in column if key.startswith(":")]
    assert not [key for key in options if key.startswith(":")]
    assert [c["field"] for c in options["columnDefs"]] == [c["field"] for c in P.ORDER_COLUMNS]
    assert options["defaultColDef"]["wrapHeaderText"] is True and options["columnDefs"][0]["pinned"] == "left"
    with locale_scope(EN):
        english = P.order_grid_options(P.order_rows(orders_snapshot()))
        texts = [c["headerName"] for c in english["columnDefs"]] + [str(v) for r in english["rowData"] for v in r.values()]
        assert not [t for t in texts if CJK.search(t)], texts
        assert english["rowData"][1]["qty"] == "Entire position" and english["rowData"][2]["flags"] == "Reduce only"
        widths = {c["field"]: c["width"] for c in english["columnDefs"]}
        assert widths["qty"] == P.ORDER_EN_WIDTHS["qty"] and widths["flags"] == P.ORDER_EN_WIDTHS["flags"]
    assert {c["field"]: c["width"] for c in options["columnDefs"]}["qty"] == 104  # 中文宽度不变


# ------------------------------------------------------------------ 指标块与分区计数（纯函数）

def kpi_positions() -> tuple[list[dict], list[dict]]:
    registered = [
        make_position(id=1, symbol="BTCUSDT", side="LONG", qty="0.010", mark_price="60100", unrealized_pnl="1.00"),
        make_position(id=2, symbol="ETHUSDT", side="SHORT", qty="2", mark_price="3000", unrealized_pnl="-5.50",
                      protection_state="none", stop_price=None, has_stop_on_exchange=False),
    ]
    external = [
        make_position(id=10, symbol="XRPUSDT", status="pending", ownership="none", qty="100", mark_price="0.5",
                      unrealized_pnl="0.25", pending_reason="out_of_scope"),
        make_position(id=11, symbol="DOGEUSDT", status="ignored", ownership="none", qty="10", mark_price=None, avg_price=None,
                      unrealized_pnl=None),
    ]
    return registered, external


def test_position_kpis_sum_with_decimals_and_count_from_the_tables():
    registered, external = kpi_positions()
    groups = group_positions(registered, external)
    kpis = P.position_kpis(registered, external, groups, loaded=True)
    assert kpis["count"]["value"] == "4" and kpis["count"]["sub"] == "登记 2 · 待确认与外部 2"
    assert kpis["long"]["value"] == "651.00" and kpis["long"]["sub"] == "净敞口 -5,349.00"
    assert kpis["long"]["hint"] == kpis["short"]["hint"] == "1 个持仓缺少价格，未计入"
    assert kpis["short"]["value"] == "6,000.00" and kpis["short"]["sub"] == "总敞口 6,651.00"
    assert kpis["upnl"]["value"] == "-4.25" and kpis["upnl"]["value_tone"] == "down" and kpis["upnl"]["sub"] == "3 个持仓计入"
    assert kpis["unprotected"]["value"] == "1" and kpis["unprotected"]["tone"] == "danger"
    assert kpis["pending"]["value"] == "2" and kpis["pending"]["sub"] == "待确认 1 · 外部 1" and kpis["pending"]["tone"] == "warn"
    assert [r["symbol"] for r in P.unprotected_rows(groups)] == ["ETHUSDT"]
    assert P.section_counts(groups) == {"managed": 2, "takeover": 0, "external": 2, "unprotected": 1}


def test_position_kpis_before_the_data_arrived_and_without_any_position():
    loading = P.position_kpis(None, None, group_positions(None, None), loaded=False)
    assert set(loading) == {key for key, *_ in P.KPI_TILES}
    assert all(v["value"] == "—" and v["sub"] == "加载中…" for v in loading.values())
    empty = P.position_kpis([], [], group_positions([], []), loaded=True)
    assert empty["count"]["value"] == "0" and empty["upnl"]["value"] == "—" and empty["upnl"]["value_tone"] == "flat"
    assert empty["long"]["value"] == "0.00" and empty["long"]["hint"] == "" and empty["unprotected"]["tone"] == "ok"
    assert empty["pending"]["tone"] == "neutral"


def test_position_kpis_in_english_have_no_chinese():
    registered, external = kpi_positions()
    with locale_scope(EN):
        kpis = P.position_kpis(registered, external, group_positions(registered, external), loaded=True)
        assert not [v for tile in kpis.values() for v in tile.values() if CJK.search(v)], kpis
        assert kpis["long"]["hint"] == "1 position without a price is excluded" and kpis["upnl"]["sub"] == "3 positions counted"


# ------------------------------------------------------------------ 告警级别与操作日志指标块（纯函数）

ALERTS = [make_alert(id=4, level="critical", message="风控触发"), make_alert(id=3, level="warning"),
          make_alert(id=2, level="warning"), make_alert(id=1, level="info"), make_alert(id=0, level="debug")]


def test_level_counts_and_the_client_side_filter():
    counts = OP.level_counts(ALERTS)
    assert counts == {"critical": 1, "warning": 2, "info": 1, "total": 5}
    assert [a["id"] for a in OP.filter_alerts(ALERTS, "warning")] == [3, 2]
    assert OP.filter_alerts(ALERTS, OP.LEVEL_ALL) == ALERTS and OP.filter_alerts(None, "info") == []
    assert OP.level_counts("bad") == {"critical": 0, "warning": 0, "info": 0, "total": 0}
    assert OP.level_summary(counts) == "共 5 条 · 严重 1 · 警告 2 · 提示 1"
    with locale_scope(EN):
        assert OP.level_summary(counts) == "5 in total · Critical 1 · Warning 2 · Info 1"


def test_oplog_kpis_count_ids_latest_and_unread():
    oplog = [make_oplog_item(id=12, action="seat.acquire", operator="admin", at_ms=START_MS - 1_000),
             make_oplog_item(id=11), make_oplog_item(id=9)]
    kpis = OP.oplog_kpis(oplog, ALERTS, loaded_oplog=True, loaded_alerts=True, unread=2, unread_tone="danger")
    assert kpis["count"]["value"] == "3" and kpis["count"]["sub"] == "编号 9 – 12"
    assert kpis["latest"]["hint"] == "seat.acquire、admin" and re.fullmatch(r"\d\d:\d\d:\d\d", kpis["latest"]["value"])
    assert kpis["alerts"]["value"] == "5" and kpis["alerts"]["tone"] == "danger"
    assert kpis["alerts"]["sub"] == "严重 1 · 警告 2 · 提示 1"
    assert kpis["unread"]["value"] == "2" and kpis["unread"]["tone"] == "danger"
    none = OP.oplog_kpis([], [], loaded_oplog=True, loaded_alerts=True, unread=0, unread_tone="info")
    assert none["count"]["sub"] == "暂无记录" and none["latest"]["value"] == "—" and none["unread"]["tone"] == "ok"
    loading = OP.oplog_kpis([], None, loaded_oplog=False, loaded_alerts=False, unread=0, unread_tone="info")
    assert all(v["value"] == "—" and v["sub"] == "加载中…" for v in loading.values())


def test_member_counts_follow_the_kernel_text_like_the_member_table():
    data = make_watchlist()
    data["members"].append({"symbol": "SOLUSDT", "direction": "LONG", "score": "6", "held": False, "avoid_reason": "无"})
    assert W.member_counts(data) == {"members": 3, "held": 1, "avoid": 1, "rejected": 1}
    assert W.member_counts(None) is None
    assert W.member_counts({"members": "x", "rejected": None}) == {"members": 0, "held": 0, "avoid": 0, "rejected": 0}


# ------------------------------------------------------------------ 页面：英文下正文没有汉字

def _kernel_column(column: dict) -> bool:
    cell_class = column.get("cellClass")
    classes = cell_class if isinstance(cell_class, list) else [cell_class]
    return "dmr-kernel-text" in classes


def body_texts(h) -> list[str]:
    """本页正文（页头所在的列）里所有元素的文字、可访问名称与提示，以及表格的列头与非内核原文列的单元格。
    承载内核原文的元素（``dmr-kernel-text`` 类或 ``lang=zh-CN``）连同子孙跳过。"""
    from nicegui import ui

    body = h.element("page-header").parent_slot.parent
    elements = list(body.descendants())
    kernel: set[int] = set()
    for element in elements:
        if "dmr-kernel-text" in element.classes or element.props.get("lang") == "zh-CN":
            kernel.add(element.id)
            kernel.update(d.id for d in element.descendants())
    texts: list[str] = []
    for element in elements:
        if element.id in kernel:
            continue
        text = getattr(element, "text", None)
        if isinstance(text, str) and text:
            texts.append(text)
        texts += [v for k in ("aria-label", "title", "label", "placeholder") if isinstance(v := element.props.get(k), str) and v]
        if isinstance(element, ui.aggrid):
            for column in element.options["columnDefs"]:
                texts.append(column["headerName"])
                if not _kernel_column(column):
                    texts += [str(row.get(column["field"], "")) for row in element.options["rowData"]]
            texts += [str(v) for v in element.options.get("localeText", {}).values()]
    return texts


def assert_no_chinese(texts: list[str]) -> None:
    leaks = sorted({t for t in texts if CJK.search(t)})
    assert not leaks, leaks


async def open_in_english(h, path: str, marker: str) -> None:
    await h.login()
    prefs.set_locale(h.browser_id(), EN)
    await h.goto(path, marker)


# ------------------------------------------------------------------ 页面：持仓

def positions_api() -> FakeKernelClient:
    api = seeded_api()
    api.set("orders", orders_snapshot())
    return api


async def test_positions_page_keeps_the_v2_elements_inside_the_v3_layout():
    async with running_console(positions_api()) as h:
        await h.login()
        await h.goto("/positions", "group-strategy")
        await h.wait_until(lambda: h.text("group-title-strategy") == "策略仓（2）", "持仓数据到达")
        # 既有标记与中文文字
        for marker in ("btn-refresh", "rowops", "rowops-reason", "takeoverops", *[f"group-{k}" for k in POSITION_GROUP_KEYS],
                       *[f"group-title-{k}" for k in POSITION_GROUP_KEYS]):
            assert h.has(marker), marker
        assert h.text("btn-refresh") == "刷新" and h.text("rowops-title") == "持仓操作"
        assert h.text("takeoverops-title") == "待确认与接管仓操作" and "dmr-h2" in h.element("rowops-title").classes
        assert [h.text(f"group-title-{k}") for k in ("mixed", "takeover", "ai", "pending", "external")] == [
            "混合仓（1）", "接管仓（1）", "AI 仓（0）", "待确认仓（1）", "外部仓（已忽略）（1）"]
        assert h.text("empty-ai") == "（无）"
        # 页头、指标块（数值与 riskviews 一致）
        assert h.text("page-header-title") == "持仓" and "dmr-page-title" in h.element("page-header-title").classes
        await h.wait_until(lambda: h.text("pos-kpi-count-value") == "6", "指标块到达")
        assert h.text("pos-kpi-unprotected-value") == "1" and "dmr-kpi--danger" in h.element("pos-kpi-unprotected").classes
        assert h.text("pos-kpi-pending-value") == "2" and h.text("pos-kpi-long-unit") == "USDT"
        value, unit = h.element("pos-kpi-long-value"), h.element("pos-kpi-long-unit")  # 单位紧跟在主值后面（同一行）
        assert value.parent_slot.parent is unit.parent_slot.parent and "dmr-kpi__value" in value.classes
        # 分区跳转：五个链接（名字与条数），指向各分区，条数带语气
        names = [[d.text for d in h.element(f"pos-jump-{k}").descendants() if "dmr-secnav__text" in d.classes] for k, *_ in P.SECTIONS]
        assert names == [["托管"], ["无保护"], ["接管"], ["外部与待确认"], ["挂单"]]
        await h.wait_until(lambda: h.text("pos-jump-orders-count") == "3", "挂单条数")
        assert [h.text(f"pos-jump-{k}-count") for k, *_ in P.SECTIONS] == ["3", "1", "1", "2", "3"]
        assert "dmr-secnav__count--danger" in h.element("pos-jump-unprotected-count").classes
        assert "dmr-secnav__count--warn" in h.element("pos-jump-external-count").classes
        for key, *_ in P.SECTIONS:
            assert h.element(f"pos-jump-{key}").props["href"] == f"#{h.element(f'pos-section-{key}').html_id}"
        assert h.element("pos-jump").props["aria-label"] == "页内分区"
        # 无保护持仓面板：与组表里标红的行相同
        assert [r["symbol"] for r in h.rows("grid-unprotected")] == ["ADAUSDT"] and h.text("pos-unprotected-title") == "无保护持仓（1）"
        # 挂单面板
        await h.wait_until(lambda: h.has("grid-orders"), "挂单到达")
        assert [r["symbol"] for r in h.rows("grid-orders")] == ["ADAUSDT", "BTCUSDT", "ETHUSDT"]
        assert h.text("pos-orders-title") == "挂单（3）" and h.text("orders-error") == ""


async def test_the_orders_panel_keeps_the_last_snapshot_and_shows_the_kernel_reason_on_error():
    api = positions_api()
    async with running_console(api) as h:
        await h.login()
        await h.goto("/positions", "group-strategy")
        await h.wait_until(lambda: h.has("grid-orders"), "挂单到达")
        api.set("orders", KernelError(503, "not_ready", "挂单快照还没就绪"))
        h.click("btn-refresh")
        await h.wait_until(lambda: h.text("orders-error") != "", "错误写进挂单面板")
        assert "挂单快照还没就绪" in h.text("orders-error") and "dmr-kernel-text" in h.element("orders-error").classes
        assert [r["symbol"] for r in h.rows("grid-orders")] == ["ADAUSDT", "BTCUSDT", "ETHUSDT"]  # 保留上一次的数据
        api.set("orders", {"system": [], "exchange_open": [], "exchange_algo": [], "snapshot_ms": START_MS})
        h.click("btn-refresh")
        await h.wait_until(lambda: h.has("empty-orders") and h.text("empty-orders") == "（交易所没有挂单）", "快照变空")
        assert h.text("orders-error") == "" and h.text("pos-orders-title") == "挂单（0）"


async def test_the_positions_page_in_english_has_no_chinese_outside_kernel_text():
    async with running_console(positions_api()) as h:
        await open_in_english(h, "/positions", "group-strategy")
        await h.wait_until(lambda: h.text("group-title-strategy") == "Strategy positions (2)", "英文持仓数据到达")
        await h.wait_until(lambda: h.has("grid-orders"), "挂单到达")
        assert h.text("page-header-title") == "Positions" and h.text("btn-refresh") == "Refresh"
        assert h.element("pos-jump").props["aria-label"] == "Page sections"
        texts = body_texts(h)
        assert {"Position actions", "Managed", "Symbol", "Long", "Methodology", "Conditional"} <= set(texts)  # 确实扫到了正文与表格
        assert_no_chinese(texts)


# ------------------------------------------------------------------ 页面：操作日志与告警

def alerts_api() -> FakeKernelClient:
    api = FakeKernelClient()
    api.set("oplog", [make_oplog_item(id=12, action="seat.acquire"), make_oplog_item(id=11)])
    api.set("alerts", [make_alert(id=3, level="critical", message="风控触发"), make_alert(id=2, level="warning"),
                       make_alert(id=1, level="info", message="重启恢复完成")])
    return api


def _fire(h, marker: str, event: str, *args) -> None:
    """像浏览器那样投递一次事件（只跑页面登记的回调；用户模拟点链接会跟着跳转，这里不需要）。参数按浏览器的 JSON 串传。"""
    client = h.user.client
    element = h.element(marker)
    listener = next(lst for lst in element._event_listeners.values() if lst.type == event)
    client.handle_event({"id": element.id, "client_id": client.id, "listener_id": listener.id,
                         "args": [json.dumps(a) for a in args]})


async def open_alerts(h) -> None:
    await h.login()
    await h.goto("/oplog", "btn-load-more")
    await h.wait_until(lambda: h.has("alerts-grid") and h.has("oplog-grid"), "两张表都到了")


async def test_the_oplog_page_has_two_panels_and_keeps_the_v2_elements():
    async with running_console(alerts_api()) as h:
        await open_alerts(h)
        assert h.text("page-header-title") == "操作日志" and h.text("btn-refresh") == "刷新"
        assert h.text("btn-load-more") == "加载更多" and h.text("oplog-count") == "已载入 2 条，已到最早一条"
        assert h.text("oplog-panel-title") == "操作日志" and h.text("alerts-panel-title") == "告警"
        assert "dmr-h2" in h.element("alerts-panel-title").classes
        assert h.element("alerts-level").props["aria-label"] == "告警级别" and h.element("alerts-level").props["role"] == "group"
        assert [h.text(f"alerts-level-{k}") for k in ("all", "critical", "warning", "info")] == ["全部", "严重", "警告", "提示"]
        assert h.element("alerts-level-all").props["aria-pressed"] == "true"
        await h.wait_until(lambda: h.text("oplog-kpi-alerts-value") == "3", "指标块到达")
        assert h.text("oplog-kpi-count-value") == "2" and h.text("oplog-kpi-count-sub") == "编号 11 – 12"
        assert "dmr-kernel-text" in h.element("oplog-kpi-latest-hint").classes  # 操作与操作人是内核原文
        assert h.element("alerts-panel").props["aria-labelledby"] == h.element("alerts-panel-title").html_id
        body = h.element("page-header").parent_slot.parent
        order = list(body.descendants())
        assert order.index(h.element("oplog-panel")) < order.index(h.element("alerts-panel"))  # 操作日志在上，告警在下


async def test_the_level_filter_works_in_the_page_marks_alerts_seen_and_obeys_the_link():
    api = alerts_api()
    async with running_console(api) as h:
        await open_alerts(h)
        assert prefs.alerts_seen(h.browser_id()) is None  # 直接打开本页（不带 section）不算看过
        calls = len(api.calls_of("alerts"))
        h.click("alerts-level-critical")
        await h.wait_until(lambda: [r["level"] for r in h.rows("alerts-grid")] == ["严重"], "只剩严重")
        assert h.element("alerts-level-critical").props["aria-pressed"] == "true"
        assert prefs.alerts_seen(h.browser_id()) == "3"  # 用了告警面板：记为已读
        assert len(api.calls_of("alerts")) - calls <= 1  # 筛选不请求内核（期间最多赶上一次定时拉取）
        h.click("alerts-level-info")
        await h.wait_until(lambda: [r["message"] for r in h.rows("alerts-grid")] == ["重启恢复完成"], "只剩提示")
        api.set("alerts", [make_alert(id=4, level="warning")])
        h.advance(60)
        await h.wait_until(lambda: h.has("alerts-empty") and h.text("alerts-empty") == "（没有这个级别的告警）", "筛空了")
        h.click("alerts-level-all")
        await h.wait_until(lambda: h.has("alerts-grid") and len(h.rows("alerts-grid")) == 1, "全部")
        api.set("alerts", [])
        h.advance(60)
        await h.wait_until(lambda: h.has("alerts-empty") and h.text("alerts-empty") == "（暂无告警）", "没有任何告警")
        # 失联时筛选按钮与其他「不改变内核状态的按钮」一样禁用
        api.fail_all(lost("timeout"))
        h.advance(60)
        await h.wait_until(lambda: h.has("banner-lost"), "失联横幅")
        await h.wait_until(lambda: not h.enabled("alerts-level-critical"), "失联禁用")
        assert not any(h.enabled(f"alerts-level-{k}") for k in ("all", "critical", "warning", "info"))


async def test_the_alerts_jump_link_marks_alerts_seen():
    async with running_console(alerts_api()) as h:
        await open_alerts(h)
        assert prefs.alerts_seen(h.browser_id()) is None
        assert h.element("oplog-jump-alerts").props["href"] == f"#{h.element('alerts-panel').html_id}"
        _fire(h, "oplog-jump-alerts", "click")
        await h.wait_until(lambda: prefs.alerts_seen(h.browser_id()) == "3", "点「告警」跳转记为已读")


async def test_alerts_count_as_seen_once_the_alerts_panel_stays_in_view():
    async with running_console(alerts_api()) as h:
        await open_alerts(h)
        sentinel = h.element("alerts-sentinel")
        assert sentinel.tag == "q-intersection" and sentinel.props["aria-hidden"] == "true"
        assert sentinel in list(h.element("alerts-panel").descendants())
        await asyncio.sleep(0.2)
        assert prefs.alerts_seen(h.browser_id()) is None  # 浏览器没报告「进入视野」：不算看过
        _fire(h, "alerts-sentinel", "visibility", True)
        _fire(h, "alerts-sentinel", "visibility", False)  # 一闪而过（表格排好版后被推出视野）：不算
        await asyncio.sleep(0.3)
        assert prefs.alerts_seen(h.browser_id()) is None
        _fire(h, "alerts-sentinel", "visibility", True)
        await h.wait_until(lambda: prefs.alerts_seen(h.browser_id()) == "3", "告警面板在视野里保持几个刷新周期后记为已读")


async def test_the_oplog_page_in_english_has_no_chinese_outside_kernel_text():
    async with running_console(alerts_api()) as h:
        await open_in_english(h, "/oplog", "btn-load-more")
        await h.wait_until(lambda: h.has("alerts-grid") and h.has("oplog-grid"), "两张表都到了")
        await h.wait_until(lambda: h.text("oplog-kpi-alerts-value") == "3", "指标块到达")
        assert h.text("page-header-title") == "Audit log" and h.text("alerts-level-critical") == "Critical"
        texts = body_texts(h)
        assert {"Alerts", "Load more", "Operator", "Warning", "Alert level"} <= set(texts)  # 确实扫到了正文与表格
        assert_no_chinese(texts)


# ------------------------------------------------------------------ 页面：选币名单

async def test_the_watchlist_kpis_show_counts_validity_and_update_time():
    async with running_console() as h:
        await h.login()
        await h.goto("/watchlist", "watchlist-status")
        await h.wait_until(lambda: h.has("watchlist-grid"), "名单到达")
        await h.wait_until(lambda: h.text("wl-kpi-members-value") == "2", "成员数")
        assert h.text("wl-kpi-members-sub") == "已持仓 1 · 需避让 1" and h.text("wl-kpi-rejected-value") == "1"
        assert h.text("watchlist-status") == "有效" and "dmr-kpi--ok" in h.element("wl-kpi-validity").classes
        assert "dmr-status-ok" in h.element("watchlist-status").classes and "dmr-kpi__value" in h.element("watchlist-status").classes
        assert h.text("watchlist-count") == "成员 2 个" and re.fullmatch(r"\d\d:\d\d:\d\d", h.text("wl-kpi-updated-value"))
        assert h.text("page-header-title") == "选币名单" and h.text("btn-refresh") == "刷新"


async def test_an_invalid_list_reason_is_kernel_text():
    api = FakeKernelClient()
    api.set("watchlist", make_watchlist(valid=False, reason="名单过期"))
    async with running_console(api) as h:
        await h.login()
        await h.goto("/watchlist", "watchlist-status")
        await h.wait_until(lambda: h.text("watchlist-status") == "无效：名单过期", "无效原因")
        assert "dmr-kernel-text" in h.element("watchlist-status").classes and "dmr-kpi--warn" in h.element("wl-kpi-validity").classes


async def test_the_watchlist_page_in_english_has_no_chinese_outside_kernel_text():
    async with running_console() as h:
        await open_in_english(h, "/watchlist", "watchlist-status")
        await h.wait_until(lambda: h.has("watchlist-grid") and h.has("rejected-grid"), "名单到达")
        await h.wait_until(lambda: h.text("wl-kpi-members-value") == "2", "成员数")
        assert h.text("watchlist-status") == "Valid" and h.text("page-header-title") == "Universe"
        texts = body_texts(h)
        assert {"List members", "Rejected members", "Members", "Held", "Symbol"} <= set(texts)  # 确实扫到了正文与表格
        assert_no_chinese(texts)

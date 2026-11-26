"""v3 W2-G2：统计页（收益分析）与逐笔交易页的新版面。

- 建页不报错；既有 ``.mark`` 与中文文字都在（v2 的元素换了位置但没少）；
- 统计页：派生指标、四张图（与统计同一时间范围的逐笔、取不全时「仅含最近 N 笔」、样本少的提示、空态与错误）、口径说明；
- 逐笔交易页：结果摘要条（只算已加载的行，与内核 ``total`` 分开写）、毛盈亏与净盈亏按各自显示值着色（P-18b、P-18c）；
- 英文界面：正文里没有汉字（内核原文所在元素带 ``dmr-kernel-text`` 或 ``lang=zh-CN``，不算）。
"""
from __future__ import annotations

import json
import re

from console_kit import START_MS, FakeKernelClient, make_stat_block, make_stats, make_trade, make_trades
from dmr_console import analytics as A
from dmr_console.client import KernelError
from dmr_console.components import grids
from dmr_console.i18n import EN_US, locale_scope
from test_console_pages_m5 import query_of, stats_api, trades_api
from ui_kit import running_console

CJK = re.compile(r"[　-〿㐀-䶿一-鿿＀-￯]")
HOUR = 3_600_000


def _trade(i: int, net: str, *, symbol: str = "BTCUSDT", gross: str | None = None, **over) -> dict:
    return make_trade(id=i, position_id=i, symbol=symbol, net_pnl=net, gross_pnl=gross if gross is not None else net,
                      close_ms=START_MS + i * HOUR, open_ms=START_MS + i * HOUR - 600_000, **over)


def analysis_trades(total: int | None = None) -> dict:
    items = [_trade(1, "2"), _trade(2, "-3", symbol="ETHUSDT"), _trade(3, "4"), _trade(4, "-1.5", symbol="ETHUSDT"),
             _trade(5, "-1", symbol="SOLUSDT"), _trade(6, "0.004", symbol="SOLUSDT", is_mixed=True)]
    data = make_trades(*reversed(items))  # 内核按平仓时间新的在前
    if total is not None:
        data["total"] = total
    return data


def stats_page_api(trades: object = None) -> FakeKernelClient:
    api = stats_api()
    api.set("trades", trades if trades is not None else analysis_trades())
    return api


def _children(element) -> list:
    return [child for slot in element.slots.values() for child in slot.children]


def _body(h):
    """外壳正文列（页头放在它的最前面）。"""
    return h.element("page-header").parent_slot.parent


def _kernel(element) -> bool:
    return "dmr-kernel-text" in element.classes or element.props.get("lang") == "zh-CN"


def visible_texts(root) -> list[str]:
    """正文里界面会显示或读屏会读的文字：文字、标签、可访问名称、下拉选项、表头与图表选项。内核原文元素整棵跳过；
    表格行里的入场原因（内核原文，单元格带 dmr-kernel-text）不算。"""
    out: list[str] = []
    stack = [root]
    while stack:
        element = stack.pop()
        if _kernel(element):
            continue
        text = getattr(element, "text", None)
        if isinstance(text, str) and text:
            out.append(text)
        for key in ("label", "aria-label", "placeholder"):
            value = element.props.get(key)
            if isinstance(value, str) and value:
                out.append(value)
        options = getattr(element, "options", None)
        if isinstance(options, dict) and "columnDefs" in options:  # AG Grid
            out.extend(str(c.get("headerName", "")) for c in options["columnDefs"])
            out.extend(str(v) for v in (options.get("localeText") or {}).values())
            for row in options.get("rowData") or []:
                out.extend(str(v) for k, v in row.items() if k != "entry_reason" and isinstance(v, str))
        elif isinstance(options, dict) and "series" in options:  # ECharts
            out.append(json.dumps(options, ensure_ascii=False))
        elif isinstance(options, dict):  # 下拉选项
            out.extend(str(v) for v in options.values())
        stack.extend(_children(element))
    return out


async def english(h) -> None:
    await h.login()
    h.click("locale-en-US")
    await h.wait_until(lambda: h.has("nav-overview") and h.text("nav-overview") == "Overview", "整页按英文重建")


# ------------------------------------------------------------------ 统计页

async def open_stats(h) -> None:
    await h.goto("/stats", "stats-title")
    await h.wait_until(lambda: h.has("stat-big-1") and h.text("stat-big-1") not in ("加载中…", "Loading…"), "统计到达")
    await h.wait_until(lambda: h.has("stats-chart-equity"), "图表画出")


V2_STATS_MARKERS = ("stats-title", "btn-refresh", "flt-since", "flt-until", "btn-stats-query", "stats-filter-error", "stats-error",
                    "stats-headline", "stat-mixed-headline", "stats-mixed-title",
                    *(f"stat-big{part}-{i}" for part in ("", "-label", "-note") for i in (1, 2, 3)),
                    *(f"stat-{block}-{key}" for block in ("detail", "mixed") for key in
                      ("count", "net_pnl", "gross_pnl", "fees", "funding", "avg_duration", "max_win", "max_loss")),
                    *(f"stats-group-title-{g}" for g in ("model", "ownership", "side", "symbol")),
                    *(f"stats-grid-{g}" for g in ("model", "ownership", "side", "symbol")))


async def test_stats_page_keeps_every_v2_element_and_adds_header_derived_metrics_charts_and_method():
    api = stats_page_api()
    async with running_console(api) as h:
        await h.login()
        await open_stats(h)
        await h.wait_until(lambda: h.has("stats-grid-symbol"), "四张分组表")
        for marker in V2_STATS_MARKERS:
            assert h.has(marker), marker
        # 既有中文文字（标题、按钮、输入框、分组标题、混合仓、口径）
        assert h.text("stats-title") == "统计" and h.element("stats-title").tag == "h1" and h.text("btn-refresh") == "刷新"
        assert h.text("btn-stats-query") == "查询"
        assert h.element("flt-since").props["label"] == "开始日期（年-月-日）"
        assert h.element("flt-until").props["label"] == "结束日期（年-月-日）"
        assert [h.text(f"stats-group-title-{g}") for g in ("model", "ownership", "side", "symbol")] == ["按模型", "按归属", "按方向",
                                                                                                    "按合约"]
        assert h.text("stats-mixed-title") == "混合仓（单列，不并入上面的任何分组）"
        assert h.text("stats-kernel-note") == ("净盈亏已扣除手续费和资金费；盈亏比 = 盈利交易平均净盈亏 ÷ |亏损交易平均净盈亏|；"
                                               "盈利率 = 净盈亏合计 ÷ 开仓名义金额合计。")
        assert h.text("stats-method-title") == "口径说明"
        assert any("夏普比率" in e.text for e in h.elements("stats-method-note-7"))  # 不提供夏普比率并说明原因
        # 分组表首列的列头按分组键取（不再从「按模型」截字，W1-A §4.3）
        assert h.element("stats-grid-model").options["columnDefs"][0]["headerName"] == "模型"
        assert h.element("stats-grid-symbol").options["columnDefs"][0]["headerName"] == "合约"
        # 先后（图表画在建页时就占好的面板里，按面板比）：三个大数字 → 绩效明细 → 派生指标 → 图表 → 分组表 → 混合仓 → 口径说明
        order = [h.element(m).id for m in ("stats-headline", "stat-detail-count", "stat-derived-max_drawdown",
                                           "stats-chart-equity-panel", "stats-group-title-model", "stat-mixed-count",
                                           "stats-kernel-note")]
        assert order == sorted(order)
        # 派生指标：按逐笔算（混合仓也算在曲线里），平均每笔净盈亏 = 内核 7.5 ÷ 4
        assert h.text("stat-derived-max_drawdown-value") == "-3.00" and h.text("stat-derived-streak-value") == "2 笔"
        assert h.text("stat-derived-avg_net-value") == "+1.88" and h.text("stat-derived-avg_net-sub") == "净盈亏合计 ÷ 笔数"
        assert h.text("stat-derived-avg_win-value") == "+2.00" and h.text("stat-derived-avg_win-sub") == "3 笔盈利"
        assert h.text("stat-derived-avg_loss-value") == "-1.83" and h.text("stat-derived-avg_loss-sub") == "3 笔亏损"
        assert "dmr-val--down" in h.element("stat-derived-max_drawdown-value").classes
        assert "dmr-val--up" in h.element("stat-big-2").classes  # 盈利率 +1.25% 按显示值着色；盈亏比、胜率不着色
        assert not {"dmr-val--up", "dmr-val--down"} & set(h.element("stat-big-1").classes + h.element("stat-big-3").classes)
        # 内核笔数 4 < 30：样本较少；逐笔取全了：没有「仅含最近」
        assert h.has("stats-sample-note") and h.text("stats-sample-note-text") == "样本较少，仅供参考"
        assert not h.has("stats-coverage") and not h.has("stats-coverage-chart")  # 隐藏的元素找不到
        # 四张图都有可访问名称；按合约不含混合仓
        for key in ("equity", "daily", "symbol", "histogram"):
            chart = h.element(f"stats-chart-{key}")
            assert chart.props["role"] == "img" and chart.props["aria-label"], key
        assert h.element("stats-chart-symbol").options["yAxis"]["data"] == ["BTCUSDT", "SOLUSDT", "ETHUSDT"]
        assert "6 笔交易" in h.element("stats-chart-equity").props["aria-label"]


async def test_stats_charts_use_the_same_date_range_as_the_stats_query_and_the_kernel_limit():
    api = stats_page_api()
    async with running_console(api) as h:
        await h.login()
        await open_stats(h)
        first = query_of(api, "trades")[-1]
        assert first == {"limit": A.ANALYSIS_LIMIT, "order": "desc"}  # 进页面：全部时间，与统计一致
        assert h.text("stats-range") == "当前区间：全部"
        h.element("flt-since").set_value("2025-10-09")
        h.element("flt-until").set_value("2025-10-10")
        h.click("btn-stats-query")
        await h.wait_until(lambda: query_of(api, "trades")[-1].get("since_ms") == 1_759_942_800_000, "逐笔带同一时间范围")
        stats_query = [q for q in query_of(api, "stats") if q.get("since_ms")][-1]
        trades_query = query_of(api, "trades")[-1]
        assert (trades_query["since_ms"], trades_query["until_ms"]) == (stats_query["since_ms"], stats_query["until_ms"])
        assert trades_query["limit"] == 1000 and trades_query["order"] == "desc" and "symbol" not in trades_query
        assert h.text("stats-range") == "当前区间：2025-10-09 至 2025-10-10"


async def test_stats_page_refetches_the_analysis_trades_when_the_stats_change_or_after_the_backstop():
    from dmr_console.pages import stats as S

    api = stats_page_api()
    async with running_console(api) as h:
        await h.login()
        await open_stats(h)
        stats_calls, trades_calls = len(query_of(api, "stats")), len(query_of(api, "trades"))
        h.advance(6)  # 一个拉取周期：统计重拉，没变 → 逐笔不重拉
        await h.wait_until(lambda: len(query_of(api, "stats")) > stats_calls, "统计重拉")
        await h.wait_until(lambda: h.text("stat-detail-count") == "4", "统计没变")
        assert len(query_of(api, "trades")) == trades_calls
        api.set("stats", make_stats(overall=make_stat_block(count=5, net_pnl="9")))  # 有交易平仓：统计变了 → 逐笔立刻重拉
        h.advance(6)
        await h.wait_until(lambda: h.text("stat-detail-count") == "5", "统计更新")
        await h.wait_until(lambda: len(query_of(api, "trades")) == trades_calls + 1, "逐笔随统计重拉")
        assert query_of(api, "trades")[-1] == {"limit": 1000, "order": "desc"}
        h.advance(S.ANALYSIS_BACKSTOP_S + 1)  # 统计没变，到兜底时间也重拉一次
        await h.wait_until(lambda: len(query_of(api, "trades")) == trades_calls + 2, "兜底重拉")


async def test_stats_page_says_when_only_the_most_recent_trades_are_in_the_charts():
    api = stats_page_api(analysis_trades(total=1500))
    async with running_console(api) as h:
        await h.login()
        await open_stats(h)
        await h.wait_until(lambda: h.has("stats-coverage"), "取不全的提示")
        assert h.text("stats-coverage-text") == "仅含最近 6 笔（共 1500 笔）"
        assert h.text("stats-coverage-chart-text") == "仅含最近 6 笔（共 1500 笔）"


async def test_stats_page_empty_and_error_states_for_the_charts():
    api = stats_page_api(make_trades())
    async with running_console(api) as h:
        await h.login()
        await h.goto("/stats", "stats-title")
        await h.wait_until(lambda: h.has("stats-chart-equity-empty"), "空态")
        for key in ("equity", "daily", "symbol", "histogram"):
            assert h.text(f"stats-chart-{key}-empty-title") == "所选区间内没有已平仓的交易"
            assert not h.has(f"stats-chart-{key}")
        assert h.text("stat-derived-max_drawdown-value") == "—"
    api = stats_page_api(KernelError(503, "unavailable", "账本暂时读不到"))
    async with running_console(api) as h:
        await h.login()
        await h.goto("/stats", "stats-title")
        await h.wait_until(lambda: "账本暂时读不到" in h.text("stats-analysis-error"), "收益分析的错误行")
        assert h.text("stats-analysis-error") == "收益分析：账本暂时读不到"
        assert "dmr-kernel-text" in h.element("stats-analysis-error").classes
        await h.wait_until(lambda: h.has("stats-chart-equity-empty"), "图表位显示取不到")
        assert h.text("stats-chart-equity-empty-title") == "暂时取不到逐笔数据"
        assert h.text("stat-big-1") == "2.50"  # 统计本身照常


async def test_stats_page_in_english_has_no_chinese_outside_kernel_text():
    api = stats_page_api()
    async with running_console(api) as h:
        await english(h)
        await open_stats(h)
        await h.wait_until(lambda: h.has("stats-grid-symbol"), "四张分组表")
        assert h.text("stats-title") == "Performance" and h.text("btn-refresh") == "Refresh"
        assert h.user.client.title == "Performance · DMR Console"
        assert [h.text(f"stat-big-label-{i}") for i in (1, 2, 3)] == ["Profit/loss ratio", "Return on notional", "Win rate"]
        assert h.element("stats-grid-model").options["columnDefs"][0]["headerName"] == "Model"
        assert h.text("stat-derived-streak-value") == "2 trades" and h.text("stats-sample-note-text") == "Small sample, for reference only"
        leaks = [t for t in visible_texts(_body(h)) if CJK.search(t)]
        assert leaks == [], leaks


# ------------------------------------------------------------------ 逐笔交易页

async def open_trades(h) -> None:
    await h.goto("/trades", "trades-title")
    await h.wait_until(lambda: h.has("trades-grid"), "逐笔交易表出现")


V2_TRADES_MARKERS = ("trades-title", "btn-refresh", "trades-count", "trades-filters", "flt-symbol", "flt-ownership", "flt-model",
                     "flt-side", "flt-since", "flt-until", "btn-trades-query", "trades-filter-error", "trades-error", "trades-grid")


async def test_trades_page_keeps_every_v2_element_and_adds_a_summary_of_the_loaded_rows():
    async with running_console(trades_api()) as h:
        await h.login()
        await open_trades(h)
        for marker in V2_TRADES_MARKERS:
            assert h.has(marker), marker
        assert h.text("trades-title") == "逐笔交易" and h.element("trades-title").tag == "h1" and h.text("btn-refresh") == "刷新"
        assert h.text("btn-trades-query") == "查询" and h.element("flt-symbol").props["label"] == "合约"
        assert [h.element(m).props["label"] for m in ("flt-ownership", "flt-model", "flt-side")] == ["归属", "模型", "方向"]
        assert h.element("flt-side").options == {"": "全部", "LONG": "多 LONG", "SHORT": "空 SHORT"}
        assert h.element("flt-ownership").options == {"": "全部", "strategy": "策略", "takeover": "接管", "ai": "AI"}
        # 摘要：已加载 2 笔（+9.40、-3.00），与内核的「共 N 笔」分开写
        assert h.text("trades-loaded") == "已加载 2 笔" and h.text("trades-net") == "+6.40"
        assert h.text("trades-win-rate") == "50.00%" and h.text("trades-split") == "盈利 1 · 亏损 1"
        assert "dmr-val--up" in h.element("trades-net").classes
        assert h.text("trades-count") == "共 2 笔" and not h.has("trades-shown-hint")  # 隐藏的元素找不到
        # 先后：页头 → 筛选 → 摘要 → 表格
        order = [h.element(m).id for m in ("trades-title", "trades-filters", "trades-loaded", "trades-count", "trades-grid")]
        assert order == sorted(order)


async def test_trades_summary_keeps_the_kernel_total_apart_when_the_table_is_truncated():
    api = FakeKernelClient()
    data = make_trades(_trade(1, "1.5"), _trade(2, "-0.5"), _trade(3, "-0.25"))
    data["total"] = 250
    api.set("trades", data)
    async with running_console(api) as h:
        await h.login()
        await open_trades(h)
        assert h.text("trades-count") == "共 250 笔，显示 3 笔"  # 既有文字不变
        assert h.text("trades-loaded") == "已加载 3 笔" and h.text("trades-net") == "+0.75" and h.text("trades-win-rate") == "33.33%"
        assert h.text("trades-shown-hint") == "表格只列出最近 3 笔；要看更早的交易，请缩小时间范围或调整筛选后再查询。"


async def test_trade_gross_and_net_follow_their_own_displayed_sign():
    api = FakeKernelClient()
    api.set("trades", make_trades(_trade(1, "1.2", gross="-0.8"), _trade(2, "-0.004", gross="0.004"), _trade(3, "0.006", gross="-2")))
    async with running_console(api) as h:
        await h.login()
        await open_trades(h)
        rows = h.rows("trades-grid")
        signs = [(r["gross"], r[grids.GROSS_SIGN_FIELD], r["net"], r[grids.NET_SIGN_FIELD]) for r in rows]
        assert signs == [("-0.80", -1, "+1.20", 1), ("+0.00", 0, "0.00", 0), ("-2.00", -1, "+0.01", 1)]
        columns = {c["field"]: c for c in h.element("trades-grid").options["columnDefs"]}
        assert columns["gross"][":cellClass"] == grids.GROSS_SIGN_CLASS_JS and grids.GROSS_SIGN_FIELD in grids.GROSS_SIGN_CLASS_JS
        assert columns["net"][":cellClass"] == grids.NET_SIGN_CLASS_JS and grids.NET_SIGN_FIELD in grids.NET_SIGN_CLASS_JS
        assert grids.KERNEL_TEXT_CLASS in columns["entry_reason"]["cellClass"]


def test_grid_rows_get_the_displayed_sign_without_touching_the_rows_passed_in():
    rows = [{"gross": "+0.00", "net": "-1.00", "net_num": -1.0}]
    options = grids.trade_grid_options(rows)
    assert options["rowData"][0][grids.GROSS_SIGN_FIELD] == 0 and options["rowData"][0][grids.NET_SIGN_FIELD] == -1
    assert rows == [{"gross": "+0.00", "net": "-1.00", "net_num": -1.0}]
    group = [{"key": "m1", "net_pnl": "+0.00", "gross_pnl": "-2.00"}]
    options = grids.stats_group_grid_options("模型", group)
    assert options["rowData"][0][grids.NET_SIGN_FIELD] == 0 and options["rowData"][0][grids.GROSS_SIGN_FIELD] == -1
    columns = {c["field"]: c for c in options["columnDefs"]}
    assert columns["gross_pnl"][":cellClass"] == grids.GROSS_SIGN_CLASS_JS and columns["key"]["headerName"] == "模型"
    assert group == [{"key": "m1", "net_pnl": "+0.00", "gross_pnl": "-2.00"}]


async def test_trades_page_in_english_has_no_chinese_outside_kernel_text():
    async with running_console(trades_api()) as h:
        await english(h)
        await open_trades(h)
        assert h.text("trades-title") == "Trades" and h.user.client.title == "Trades · DMR Console"
        assert h.element("flt-side").options == {"": "All", "LONG": "Long", "SHORT": "Short"}
        assert h.text("trades-loaded") == "2 trades loaded" and h.text("trades-count") == "2 trades in total"
        leaks = [t for t in visible_texts(_body(h)) if CJK.search(t)]
        assert leaks == [], leaks


def test_trade_and_stats_columns_fit_english_headers_and_keep_the_chinese_widths():
    zh = grids.trade_grid_options([])
    assert [c["width"] for c in zh["columnDefs"]] == [152, 152, 120, 76, 64, 76, 68, 96, 128, 128, 96, 80, 80, 96, 80, 96, 320, 120]
    with locale_scope(EN_US):
        en = grids.trade_grid_options([])
        stats_en = grids.stats_group_grid_options("模型", [{"key": "Model 1 · Fully automated quant trading"}])
    for column in en["columnDefs"]:
        assert column["width"] >= grids.text_px(column["headerName"]) + grids.HEADER_PAD_PX, column
    assert [c["field"] for c in en["columnDefs"]] == [c["field"] for c in zh["columnDefs"]]
    # 统计分组表：首列按最长的分组名放宽（230–340），手机上收窄并可悬停看全名；数值列表头可换行、放得下最长的词
    stats_zh = grids.stats_group_grid_options("模型", [{"key": "模型 1 · 完全自动化量化交易"}])
    key_zh, key_en = stats_zh["columnDefs"][0], stats_en["columnDefs"][0]
    assert key_zh["width"] == grids.STATS_KEY_WIDTH and grids.STATS_KEY_WIDTH < key_en["width"] <= grids.STATS_KEY_MAX
    assert key_en[":width"] == f"window.innerWidth < 768 ? 148 : {key_en['width']}" and key_en["tooltipField"] == "key"
    assert key_zh["pinned"] == "left"
    assert [c["width"] for c in stats_zh["columnDefs"][1:]] == [100, 105, 100, 85, 110, 110, 100, 100]
    for column in stats_en["columnDefs"][1:]:
        assert column["wrapHeaderText"] and column["autoHeaderHeight"]
        assert column["minWidth"] == column["width"] >= max(grids.text_px(w) for w in column["headerName"].split()) + 36
    longest = grids.stats_group_grid_options("合约", [{"key": "X" * 80}])["columnDefs"][0]
    assert longest["width"] == grids.STATS_KEY_MAX

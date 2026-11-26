"""v3 收益分析（dmr_console.analytics，纯逻辑，Decimal）：逐笔数据 → 累计净盈亏与回撤、最长连续亏损、盈亏笔均值、按日与按合约汇总、
单笔净盈亏分布、覆盖范围（「仅含最近 N 笔」）；内核 /stats 的净盈亏合计 ÷ 笔数；图表选项（颜色取 CSS 令牌的常量 JS，不含内核数据）；
显示值的正负（P-18c：显示为 0.00 时不着色）。另含控制器里统计页专用的逐笔拉取（与逐笔交易页的数据分开）。
"""
from __future__ import annotations

import json
import re
from datetime import timedelta, timezone
from decimal import Decimal

import pytest

from console_kit import START_MS, FakeKernelClient, ManualClock, GOOD_TOKEN, lost, make_stat_block, make_trade, make_trades
from dmr_console import analytics as A
from dmr_console.client import KernelError
from dmr_console.i18n import EN_US, locale_scope

UTC7 = timezone(timedelta(hours=7))
CJK = re.compile(r"[　-〿㐀-䶿一-鿿＀-￯]")
HOUR = 3_600_000


def trade(i: int, net: str, *, symbol: str = "BTCUSDT", close_ms: int | None = None, mixed: bool = False, **over) -> dict:
    return make_trade(id=i, symbol=symbol, net_pnl=net, close_ms=START_MS + i * HOUR if close_ms is None else close_ms,
                      is_mixed=mixed, **over)


def points(*nets: str) -> list:
    return A.trade_points(make_trades(*(trade(i, n) for i, n in enumerate(nets, start=1))))


# ------------------------------------------------------------------ 解析与覆盖范围

def test_trade_points_parse_sort_by_close_time_and_skip_bad_items():
    data = {"items": [trade(3, "1.5", close_ms=START_MS + 30), trade(1, "-2", close_ms=START_MS + 10), "junk", {"id": 9},
                      trade(2, "abc"), trade(4, "0.5", close_ms=None) | {"close_ms": "x"}, trade(5, "3", close_ms=START_MS + 10)],
            "total": 7}
    got = A.trade_points(data)
    assert [(p.trade_id, p.net) for p in got] == [(1, Decimal("-2")), (5, Decimal("3")), (3, Decimal("1.5"))]
    assert A.trade_points(None) == [] and A.trade_points({"items": "x"}) == [] and A.trade_points([1, 2]) == []


def test_coverage_says_when_only_the_most_recent_trades_were_fetched():
    full = A.coverage(make_trades(trade(1, "1"), trade(2, "2")))
    assert (full.loaded, full.total, full.truncated) == (2, 2, False)
    part = A.coverage({"items": [trade(1, "1")], "total": 5})
    assert (part.loaded, part.total, part.truncated) == (1, 5, True)
    assert A.coverage_text(part) == "仅含最近 1 笔（共 5 笔）" and A.coverage_text(full) == ""
    odd = A.coverage({"items": [trade(1, "1"), "junk"], "total": True})
    assert (odd.loaded, odd.total, odd.truncated) == (1, None, False)
    assert A.coverage(None).loaded == 0


# ------------------------------------------------------------------ 累计净盈亏、回撤、连续亏损

def test_equity_curve_accumulates_from_zero_and_tracks_the_running_peak_and_drawdown():
    curve = A.equity_curve(points("2", "-3", "4", "-1.5", "-1"))
    assert [c.cumulative for c in curve] == [Decimal(x) for x in ("2", "-1", "3", "1.5", "0.5")]
    assert [c.peak for c in curve] == [Decimal(x) for x in ("2", "2", "3", "3", "3")]
    assert [c.drawdown for c in curve] == [Decimal(x) for x in ("0", "-3", "0", "-1.5", "-2.5")]
    first_loss = A.equity_curve(points("-2", "1"))
    assert [c.peak for c in first_loss] == [Decimal(0), Decimal(0)]  # 起点 0 也是高点
    assert [c.drawdown for c in first_loss] == [Decimal("-2"), Decimal("-1")]


def test_max_drawdown_is_the_deepest_fall_from_a_previous_high_with_its_interval():
    curve = A.equity_curve(points("2", "-3", "4", "-1.5", "-1"))
    dd = A.max_drawdown(curve)
    assert dd.amount == Decimal("3") and (dd.peak_index, dd.trough_index) == (0, 1)
    assert dd.peak_ms == curve[0].point.close_ms and dd.trough_ms == curve[1].point.close_ms
    later = A.max_drawdown(A.equity_curve(points("1", "-0.5", "5", "-2", "-2.5", "1")))
    assert later.amount == Decimal("4.5") and (later.peak_index, later.trough_index) == (2, 4)
    from_start = A.max_drawdown(A.equity_curve(points("-1", "-2", "0.5")))
    assert from_start.amount == Decimal("3") and from_start.peak_index == -1 and from_start.peak_ms is None
    equal_highs = A.max_drawdown(A.equity_curve(points("2", "0", "-1")))
    assert equal_highs.peak_index == 1  # 回到同一高点后再跌：从最近一次高点算起
    assert A.max_drawdown(A.equity_curve(points("1", "2", "0"))) is None  # 只涨不跌（含持平）
    assert A.max_drawdown([]) is None


def test_longest_losing_streak_counts_consecutive_losses_and_flat_trades_break_it():
    assert A.longest_losing_streak(points("-1", "-2", "1", "-1", "-1", "-1", "0", "-1")) == 3
    assert A.longest_losing_streak(points("1", "2")) == 0 and A.longest_losing_streak([]) == 0
    assert A.longest_losing_streak(points("-0.01")) == 1


def test_win_and_loss_means_come_from_the_trades():
    wl = A.win_loss(points("3", "-1", "1", "0", "-2"))
    assert (wl.wins, wl.losses, wl.flats) == (2, 2, 1)
    assert wl.avg_win == Decimal(2) and wl.avg_loss == Decimal("-1.5")
    none = A.win_loss(points("0"))
    assert none.avg_win is None and none.avg_loss is None and none.flats == 1


def test_average_net_per_trade_is_the_kernel_total_divided_by_the_kernel_count():
    assert A.average_net(make_stat_block(net_pnl="7.5", count=4)) == Decimal("1.875")
    assert A.average_net({"net": "-3", "trades": 2}) == Decimal("-1.5")  # 别名与 tradeviews 相同
    for bad in (make_stat_block(count=0), make_stat_block(net_pnl=None), {"count": True, "net_pnl": "1"}, None, "x"):
        assert A.average_net(bad) is None
    assert A.kernel_count(make_stat_block(count=12)) == 12 and A.kernel_count({}) is None


def test_small_samples_are_flagged_below_thirty_trades():
    assert A.small_sample(29) and A.small_sample(1) and not A.small_sample(30) and not A.small_sample(0)
    assert not A.small_sample(None)


# ------------------------------------------------------------------ 按日、按合约、分布

def test_daily_net_groups_by_the_local_close_date():
    late = START_MS - 9 * HOUR  # 2025-10-08 23:53:20 UTC = 2025-10-09 06:53:20（+07）
    data = make_trades(trade(1, "1.5", close_ms=late), trade(2, "-0.5", close_ms=START_MS), trade(3, "2", close_ms=START_MS + 20 * HOUR))
    days = A.daily_net(A.trade_points(data), tz=UTC7)
    assert [(b.key, b.net, b.count) for b in days] == [("2025-10-09", Decimal("1.0"), 2), ("2025-10-10", Decimal("2"), 1)]
    assert [(b.key, b.count) for b in A.daily_net(A.trade_points(data), tz=timezone.utc)] == [
        ("2025-10-08", 1), ("2025-10-09", 1), ("2025-10-10", 1)]


def test_symbol_net_excludes_mixed_positions_and_sorts_by_net():
    data = make_trades(trade(1, "1", symbol="ETHUSDT"), trade(2, "-2", symbol="BTCUSDT"), trade(3, "3", symbol="ETHUSDT"),
                       trade(4, "50", symbol="SOLUSDT", mixed=True), trade(5, "0.5", symbol="XRPUSDT"))
    rows = A.symbol_net(A.trade_points(data))
    assert [(b.key, b.net, b.count) for b in rows] == [("ETHUSDT", Decimal(4), 2), ("XRPUSDT", Decimal("0.5"), 1),
                                                         ("BTCUSDT", Decimal(-2), 1)]
    many = [A.Bucket(f"S{i:02d}", Decimal(30 - i), 1) for i in range(30)]
    kept, trimmed = A.trim_buckets(many, limit=20)
    assert trimmed and [b.key for b in kept] == [f"S{i:02d}" for i in (*range(10), *range(20, 30))]
    assert A.trim_buckets(many[:20], limit=20) == (many[:20], False)


def test_nice_widths_are_one_two_or_five_times_a_power_of_ten():
    assert A.nice_width(Decimal("0.0345")) == Decimal("0.05")
    assert A.nice_width(Decimal("1")) == Decimal("1") and A.nice_width(Decimal("1.2")) == Decimal("2")
    assert A.nice_width(Decimal("2.5")) == Decimal("5") and A.nice_width(Decimal("7")) == Decimal("10")
    assert A.nice_width(Decimal("130")) == Decimal("200") and A.nice_width(Decimal(0)) == Decimal(1)


def test_histogram_bins_start_on_multiples_of_the_width_so_zero_is_always_an_edge():
    pts = points("-2.97", "-0.46", "-0.33", "0.03", "1.42", "1.81", "-6.61", "-0.18", "-0.36", "-1.9", "-0.38")
    hist = A.histogram(pts)
    assert hist.width == Decimal(2)
    assert [(b.low, b.high) for b in hist.bins] == [(Decimal(x), Decimal(x) + 2) for x in (-8, -6, -4, -2, 0)]
    assert [b.count for b in hist.bins] == [1, 0, 1, 6, 3]
    assert sum(b.count for b in hist.bins) == len(pts)
    assert all(b.high <= 0 or b.low >= 0 for b in hist.bins)
    edge = A.histogram(points("0", "1", "2"))  # 恰好落在边上的最大值也有自己的区间（左闭右开）
    assert sum(b.count for b in edge.bins) == 3 and edge.bins[-1].low <= Decimal(2) < edge.bins[-1].high
    single = A.histogram(points("-2.5"))
    assert len(single.bins) >= 1 and sum(b.count for b in single.bins) == 1
    assert A.histogram([]).bins == [] and A.histogram([]).width is None
    assert A.bin_label(A.Bin(Decimal("-0.5"), Decimal("0"), 3), Decimal("0.5")) == "-0.5 ~ 0.0"
    assert A.bin_label(A.Bin(Decimal("1000"), Decimal("2000"), 1), Decimal("1000")) == "1,000 ~ 2,000"


# ------------------------------------------------------------------ 显示值的正负（P-18c）与逐笔摘要

def test_shown_sign_follows_the_displayed_two_decimal_value():
    assert A.shown_sign("+1.23") == 1 and A.shown_sign("-0.01") == -1 and A.shown_sign("1,234.50") == 1
    assert A.shown_sign("-0.21%") == -1 and A.shown_sign("+1.25%") == 1 and A.shown_sign("0.00%") == 0  # 统计页的盈利率
    for zero in ("+0.00", "0.00", "-0.00", "—", "", None, "abc", 5, "%"):
        assert A.shown_sign(zero) == 0, zero
    assert A.money_sign(Decimal("0.004")) == 0 and A.money_sign(Decimal("-0.005")) == -1 and A.money_sign(None) == 0


def test_loaded_summary_covers_only_the_loaded_rows():
    data = {"items": [trade(1, "3"), trade(2, "-1"), trade(3, "0"), trade(4, "x"), "junk"], "total": 40}
    s = A.loaded_summary(data)
    assert (s.loaded, s.counted, s.wins, s.losses, s.total) == (4, 3, 1, 1, 40)
    assert s.net == Decimal(2) and s.win_rate == Decimal(1) / Decimal(3)
    texts = A.loaded_summary_texts(s)
    assert texts == {"loaded": "已加载 4 笔", "net": "+2.00", "net_sign": 1, "win_rate": "33.33%", "split": "盈利 1 · 亏损 1"}
    empty = A.loaded_summary_texts(A.loaded_summary({"items": [], "total": 0}))
    assert empty["net"] == "—" and empty["win_rate"] == "—" and empty["net_sign"] == 0 and empty["loaded"] == "已加载 0 笔"


# ------------------------------------------------------------------ 指标文字

def test_metric_texts_for_the_kpi_tiles():
    data = make_trades(trade(1, "2"), trade(2, "-3"), trade(3, "4"), trade(4, "-1.5"), trade(5, "-1"))
    analysis = A.analyze(data, tz=UTC7)
    texts = A.metric_texts(analysis, overall=make_stat_block(net_pnl="0.5", count=5))
    assert texts["max_drawdown"]["value"] == "-3.00" and texts["max_drawdown"]["tone"] == "down"
    assert texts["max_drawdown"]["sub"] == "2025-10-09 16:53 → 2025-10-09 17:53"
    assert texts["streak"]["value"] == "2 笔"
    assert texts["avg_net"] == {"value": "+0.10", "tone": "up", "sub": "净盈亏合计 ÷ 笔数"}
    assert texts["avg_win"]["value"] == "+3.00" and texts["avg_win"]["sub"] == "2 笔盈利"
    assert texts["avg_loss"]["value"] == "-1.83" and texts["avg_loss"]["sub"] == "3 笔亏损" and texts["avg_loss"]["tone"] == "down"
    blank = A.metric_texts(A.analyze(make_trades(), tz=UTC7), overall=None)
    assert {k: v["value"] for k, v in blank.items()} == {"max_drawdown": "—", "streak": "—", "avg_net": "—", "avg_win": "—",
                                                         "avg_loss": "—"}
    flat = A.metric_texts(A.analyze(make_trades(trade(1, "1"), trade(2, "2")), tz=UTC7), overall=None)
    assert flat["max_drawdown"]["value"] == "0.00" and flat["max_drawdown"]["sub"] == "区间内没有回撤" and flat["streak"]["value"] == "0 笔"
    start = A.metric_texts(A.analyze(make_trades(trade(1, "-1")), tz=UTC7), overall=None)
    assert start["max_drawdown"]["sub"] == "区间起点 → 2025-10-09 16:53"


def test_metric_texts_in_english_have_no_chinese():
    data = make_trades(trade(1, "2"), trade(2, "-3"), trade(3, "-1"))
    with locale_scope(EN_US):
        texts = A.metric_texts(A.analyze(data, tz=UTC7), overall=make_stat_block())
        assert texts["streak"]["value"] == "2 trades" and texts["avg_win"]["sub"] == "1 winning trade"
        assert texts["avg_loss"]["sub"] == "2 losing trades"
        summary = A.loaded_summary_texts(A.loaded_summary({"items": [trade(1, "1")], "total": 3}))
        assert summary["loaded"] == "1 trade loaded" and summary["split"] == "1 won · 0 lost"
        assert A.coverage_text(A.coverage({"items": [trade(1, "1")], "total": 3})) == "Only the most recent 1 of 3 trades"
        blob = json.dumps([texts, summary, A.method_notes(UTC7_LABEL)], ensure_ascii=False)
        assert not CJK.search(blob), blob


UTC7_LABEL = "UTC+07:00"


# ------------------------------------------------------------------ 图表选项

def _dynamic(option) -> set[str]:
    """选项里所有「:」前缀键的值（NiceGUI 在浏览器里当 JS 求值的部分）。"""
    found: set[str] = set()
    if isinstance(option, dict):
        for key, value in option.items():
            if isinstance(key, str) and key.startswith(":"):
                found.add(value)
            else:
                found |= _dynamic(value)
    elif isinstance(option, list):
        for value in option:
            found |= _dynamic(value)
    return found


def _analysis(*nets: str, **over):
    return A.analyze(make_trades(*(trade(i, n, **over) for i, n in enumerate(nets, start=1))), tz=UTC7)


def test_the_equity_chart_draws_cumulative_peak_and_drawdown_with_the_max_drawdown_shaded():
    analysis = _analysis("2", "-3", "4", "-1.5", "-1")
    option = A.equity_option(analysis, updown="global")
    names = [s["name"] for s in option["series"]]
    assert names == ["累计净盈亏", "历史高点", "回撤"]
    cum, peak, dd = (s["data"] for s in option["series"])
    assert cum == [2.0, -1.0, 3.0, 1.5, 0.5] and peak == [2.0, 2.0, 3.0, 3.0, 3.0] and dd == [0.0, -3.0, 0.0, -1.5, -2.5]
    assert option["xAxis"][0]["data"][0] == "2025-10-09 16:53:20"  # 本机时区的平仓时间
    area = option["series"][0]["markArea"]["data"]
    assert area == [[{"xAxis": 0}, {"xAxis": 1}]]
    assert option["animation"] is False
    assert A.equity_aria(analysis) == "累计净盈亏与回撤图：5 笔交易，期末累计 0.50 USDT，最大回撤 3.00 USDT"
    assert all(isinstance(v, float) for v in cum + peak + dd)
    assert str(dd[0]) == "0.0"  # 不出现 -0.0（提示框会显示成 -0.00）
    no_dd = A.equity_option(_analysis("1", "2"), updown="global")
    assert "markArea" not in no_dd["series"][0]


def test_bar_and_histogram_colours_follow_the_up_down_habit_through_css_tokens():
    analysis = _analysis("2", "-3", "0.001")
    daily = A.daily_option(analysis, updown="global")
    colours = [item["itemStyle"][":color"] for item in daily["series"][0]["data"]]
    assert len(colours) == 1 and "--dmr-red" in colours[0]  # 当天合计 -0.999 → 跌色（绿涨红跌）
    cn = A.daily_option(analysis, updown="cn")
    assert "--dmr-green" in cn["series"][0]["data"][0]["itemStyle"][":color"]  # 红涨绿跌：跌用绿
    symbols = A.symbol_option(_analysis("2", "-3", symbol="BTCUSDT"), updown="global")
    assert symbols["yAxis"]["data"] == ["BTCUSDT"] and symbols["series"][0]["data"][0]["value"] == -1.0
    flat = A.symbol_option(A.analyze(make_trades(trade(1, "0.001", symbol="ETHUSDT")), tz=UTC7), updown="global")
    assert "--dmr-flat" in flat["series"][0]["data"][0]["itemStyle"][":color"]  # 显示为 0.00：中性色
    hist = A.histogram_option(_analysis("-2.97", "-0.46", "1.42"), updown="global")
    assert [b["value"] for b in hist["series"][0]["data"]] == [1, 0, 1, 0, 1]  # 区间宽 1：-3~-2、-2~-1、-1~0、0~1、1~2
    assert hist["xAxis"]["data"] == ["-3 ~ -2", "-2 ~ -1", "-1 ~ 0", "0 ~ 1", "1 ~ 2"]
    for item, label in zip(hist["series"][0]["data"], hist["xAxis"]["data"]):
        low = Decimal(label.split(" ~ ")[0].replace(",", ""))
        assert ("--dmr-green" if low >= 0 else "--dmr-red") in item["itemStyle"][":color"]


def test_chart_options_only_carry_constant_javascript_never_kernel_data():
    evil = "'); alert(1); //</script>"
    benign = _analysis("2", "-3", "1")
    hostile = A.analyze(make_trades(trade(1, "2", symbol=evil), trade(2, "-3", symbol=evil, entry_reason=evil)), tz=UTC7)
    for build in (A.equity_option, A.daily_option, A.symbol_option, A.histogram_option):
        for updown in ("global", "cn"):
            snippets = _dynamic(build(hostile, updown=updown))
            assert snippets and snippets <= A.CHART_JS, snippets - A.CHART_JS
            assert not any(evil in s for s in snippets)
            assert _dynamic(build(benign, updown=updown)) <= A.CHART_JS
    for snippet in A.CHART_JS:
        assert "dmr" not in snippet or re.search(r"--dmr-[a-z0-9-]+'", snippet)


def test_token_js_reads_a_known_css_token_with_a_light_fallback():
    assert A.token_js("chart-1") == "getComputedStyle(document.body).getPropertyValue('--dmr-chart-1').trim() || '#4f46e5'"
    with pytest.raises(KeyError):
        A.token_js("whatever")


def test_chart_texts_are_english_in_english_and_symbols_stay_as_given():
    with locale_scope(EN_US):
        analysis = _analysis("2", "-3", symbol="哈基米USDT")
        texts = json.dumps([A.equity_option(analysis, updown="global")["series"], A.daily_option(analysis, updown="global")["series"],
                            A.histogram_option(analysis, updown="global")["series"], A.equity_aria(analysis),
                            A.daily_aria(analysis), A.histogram_aria(analysis)], ensure_ascii=False)
        assert not CJK.search(texts), texts
        assert A.symbol_option(analysis, updown="global")["yAxis"]["data"] == ["哈基米USDT"]  # 内核给的合约名原样
        assert "Cumulative net PnL" in texts


def test_aria_labels_never_contain_the_words_reserved_for_e2e_locators():
    analysis = _analysis("2", "-3", "1")
    for text in (A.equity_aria(analysis), A.daily_aria(analysis), A.symbol_aria(analysis), A.histogram_aria(analysis)):
        assert text and not any(word in text for word in ("合约", "口令", "用户名", "名义金额")), text


# ------------------------------------------------------------------ 控制器：统计页专用的逐笔拉取

def _controller(api: FakeKernelClient):
    from dmr_console.live import LiveController
    from dmr_console.session import ConsoleSession

    clock = ManualClock()
    session = ConsoleSession(browser_id="b1", token=GOOD_TOKEN, operator="admin", session_id="sess-1", idle_timeout_min=30,
                             opened_ms=clock.now_ms(), last_seen_ms=clock.now_ms())
    return LiveController(api, session, clock, tz=UTC7), clock


async def test_stats_trades_are_fetched_with_the_window_the_kernel_limit_and_kept_apart_from_the_trades_page():
    api = FakeKernelClient()
    api.set("trades", lambda token, **q: make_trades(trade(1, "1"), trade(2, "-2")))
    controller, clock = _controller(api)
    await controller.refresh_trades({"symbol": "BTCUSDT"})
    trades_before = (controller.trades, controller.versions["trades"], dict(controller.trades_query))
    await controller.refresh_stats_trades({"since_ms": 1, "until_ms": 2})
    query = [kw for (name, _, kw) in api.calls if name == "trades"][-1]
    assert query == {"since_ms": 1, "until_ms": 2, "limit": A.ANALYSIS_LIMIT, "order": "desc"} and A.ANALYSIS_LIMIT == 1000
    assert controller.loaded("stats_trades") and controller.versions["stats_trades"] == 1
    assert len(controller.stats_trades["items"]) == 2
    assert (controller.trades, controller.versions["trades"], controller.trades_query) == trades_before  # 逐笔交易页的数据不动
    await controller.refresh_stats_trades()  # 定时刷新沿用上次的范围
    assert [kw for (name, _, kw) in api.calls if name == "trades"][-1]["since_ms"] == 1
    assert controller.versions["stats_trades"] == 1  # 数据没变，版本不动
    assert not await controller.refresh_stats_trades_if_due(max_age_s=5)
    clock.advance(6)
    assert await controller.refresh_stats_trades_if_due(max_age_s=5)


async def test_stats_trades_errors_are_kept_per_part_and_a_transport_failure_is_a_lost_link():
    api = FakeKernelClient()
    api.set("trades", KernelError(503, "unavailable", "账本暂时读不到"))
    controller, _ = _controller(api)
    await controller.refresh_stats_trades({})
    assert controller.errors["stats_trades"] == "账本暂时读不到" and not controller.link.status.lost
    assert "trades" not in controller.errors
    api.set("trades", lost("timeout"))
    await controller.refresh_stats_trades()
    assert controller.link.status.lost

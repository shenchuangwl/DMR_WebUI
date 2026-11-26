"""v3 W2-G4 K 线页：页头与工具条（既有合约、周期、查看、刷新的文字与标记不变）、图表面板、宽屏右侧摘要栏（行情摘要、
本合约持仓、近期成交、止损摘要）、K 线涨跌色跟随习惯与主题、未平仓持仓的当前止损线（P-18d）、英文界面。

只新增用例；既有的 K 线用例（test_console_pages_m5、test_console_p10_theme）照旧断言图表系列、摘要文字、查询参数、
空态与错误、主题重建与止损线颜色。
"""
from __future__ import annotations

import asyncio
import re

from console_kit import START_MS, FakeKernelClient, lost, make_candles, make_position
from dmr_console.client import KernelError
from ui_kit import UTC7, running_console

CJK = re.compile(r"[　-〿㐀-䶿一-鿿＀-￯]")
OPEN_STOP = {"position_id": 1, "price": "99.5", "from_ms": START_MS - 2 * 900_000, "to_ms": None}


def _children(element) -> list:
    return list(element.default_slot.children)


def _candle_colours(options: dict) -> dict:
    (candle,) = [s for s in options["series"] if s["type"] == "candlestick"]
    return candle.get("itemStyle", {})


# ------------------------------------------------------------------ kline_option 的配色参数（纯函数）

def test_kline_option_without_a_palette_is_unchanged():
    """不给配色时与原来完全相同：蜡烛用 ECharts 默认色，开仓、平仓与止损线用原来的固定色（中文输出不变）。"""
    from dmr_console.tradeviews import kline_option

    plain = kline_option(make_candles(), tz=UTC7)
    assert kline_option(make_candles(), tz=UTC7, palette=None) == plain
    series = {s["name"]: s for s in plain["series"]}
    assert "itemStyle" not in series["K线"] and "lineStyle" not in series["DMR"] and "itemStyle" not in series["DMR"]
    assert series["开仓"]["itemStyle"] == {"color": "#2e7d32"} and series["平仓"]["itemStyle"] == {"color": "#ef6c00"}
    assert series["止损 1"]["lineStyle"] == {"type": "dashed", "width": 1.5, "color": "#c62828"}
    assert series["止损 1"]["itemStyle"] == {"color": "#c62828"}


def test_kline_option_with_a_palette_only_changes_colours():
    from dmr_console.tradeviews import kline_option

    palette = {"up": "#00aa00", "down": "#aa0000", "dmr": "#4f46e5", "entry": "#1570ef", "exit": "#dc6803"}
    plain = kline_option(make_candles(), tz=UTC7)
    coloured = kline_option(make_candles(), tz=UTC7, palette=palette)
    series = {s["name"]: s for s in coloured["series"]}
    assert series["K线"]["itemStyle"] == {"color": "#00aa00", "color0": "#aa0000", "borderColor": "#00aa00", "borderColor0": "#aa0000"}
    assert series["DMR"]["lineStyle"] == {"color": "#4f46e5"} and series["DMR"]["itemStyle"] == {"color": "#4f46e5"}
    assert series["开仓"]["itemStyle"] == {"color": "#1570ef"} and series["平仓"]["itemStyle"] == {"color": "#dc6803"}
    assert series["止损 1"]["lineStyle"]["color"] == "#c62828"  # 止损线没给就照旧（深色由页面另换）
    strip = {"itemStyle", "lineStyle"}
    for a, b in zip(plain["series"], coloured["series"]):  # 名字、数据、线型、其余键都不变
        assert {k: v for k, v in a.items() if k not in strip} == {k: v for k, v in b.items() if k not in strip}
    assert {k: v for k, v in plain.items() if k != "series"} == {k: v for k, v in coloured.items() if k != "series"}
    partial = kline_option(make_candles(), tz=UTC7, palette={"up": "#00aa00"})  # 只给一半的涨跌色：蜡烛不改
    assert "itemStyle" not in {s["name"]: s for s in partial["series"]}["K线"]


def test_the_legend_moves_to_the_top_without_changing_its_entries():
    """ECharts 6 默认把图例放在底部，图表矮时压住副图的时间标签；页面只把它挪到顶部（主图上方留有 48px）。"""
    from dmr_console.pages import kline
    from dmr_console.tradeviews import kline_option

    plain = kline_option(make_candles(), tz=UTC7)
    styled = kline.styled_option(kline_option(make_candles(), tz=UTC7))
    assert styled["legend"] == {**plain["legend"], "top": 8} and styled["legend"]["data"] == ["K线", "DMR", "开仓", "平仓"]
    assert styled["grid"] == plain["grid"] and plain["grid"][0]["top"] == 48 and "top" not in plain["legend"]


def test_the_page_palette_follows_the_up_down_habit_and_the_theme():
    from dmr_console.components.theme import chart_palette, updown_colors
    from dmr_console.pages import kline

    for habit in ("global", "cn"):
        for dark in (None, False, True):
            palette = kline.kline_palette(habit, dark)
            assert (palette["up"], palette["down"]) == updown_colors(habit, dark)
            chart = chart_palette(dark)
            assert (palette["dmr"], palette["entry"], palette["exit"]) == (chart[0], chart[4], chart[2])
    assert kline.kline_palette("cn", None)["up"] == kline.kline_palette("global", None)["down"]  # 红涨绿跌：互换


# ------------------------------------------------------------------ 页面

def kline_api(**over) -> FakeKernelClient:
    api = FakeKernelClient()
    api.set("candles", make_candles(**over))
    return api


async def open_kline(h) -> None:
    await h.login()
    await h.goto("/kline", "kline-title")
    await h.wait_until(lambda: h.has("kline-chart"), "图表出现")


def _query(api: FakeKernelClient) -> list[dict]:
    return [kwargs for (name, _args, kwargs) in api.calls if name == "candles"]


def _kernel(element) -> bool:
    """自身或祖先带 lang=zh-CN 或 dmr-kernel-text：内核原文，不算界面文字。"""
    return any("dmr-kernel-text" in node.classes or node.props.get("lang") == "zh-CN"
               for node in element.ancestors(include_self=True))


def _page_texts(h) -> list[str]:
    """页头与正文列里的全部文字与可读属性（含隐藏元素），内核原文除外；图表另取系列名。"""
    body = h.element("page-header").parent_slot.parent
    texts: list[str] = []
    for element in body.descendants(include_self=True):
        if _kernel(element):
            continue
        text = getattr(element, "text", None)
        if isinstance(text, str):
            texts.append(text)
        for prop in ("label", "aria-label", "title", "placeholder"):
            if isinstance(element.props.get(prop), str):
                texts.append(element.props[prop])
        options = getattr(element, "options", None)
        if isinstance(options, dict) and "series" in options:
            texts += [s.get("name", "") for s in options["series"]]
        elif isinstance(options, dict):
            texts += [v for v in options.values() if isinstance(v, str)]
    return texts


async def test_existing_controls_keep_their_text_and_markers_in_the_new_header_and_toolbar():
    async with running_console(kline_api()) as h:
        await open_kline(h)
        title = h.element("kline-title")
        assert title is h.element("page-header-title") and title.text == "K 线"  # 既有标记随标题进了页头
        assert h.text("btn-refresh") == "刷新" and h.text("btn-kline-load") == "查看"
        assert h.element("kline-symbol").props["label"] == "合约" and h.element("kline-tf").props["label"] == "周期"
        assert h.element("kline-tf").options == {"15m": "15 分钟", "1h": "1 小时"}
        for marker in ("kline-input-error", "kline-error", "kline-summary", "kline-chart"):
            assert h.has(marker), marker
        assert h.text("kline-summary") == "K 线 6 根 · 开仓标记 1 个 · 平仓标记 1 个 · 止损线 2 段"
        # 版面：页头 → 工具条（合约、周期、查看）→ 图表面板 + 摘要栏
        toolbar = h.element("kline-toolbar")
        assert {e.id for e in toolbar.descendants()} >= {h.element(m).id for m in ("kline-symbol", "kline-tf", "btn-kline-load")}
        side = h.element("kline-side")
        assert {e.id for e in side.descendants()} >= {h.element(m).id for m in ("kline-market", "kline-positions", "kline-trades",
                                                                               "kline-stops", "kline-summary")}
        assert h.element("kline-chart").id in {e.id for e in h.element("kline-chart-panel").descendants()}
        assert h.text("kline-chart-panel-title") == "BTCUSDT · 15 分钟"


async def test_the_summary_column_is_computed_from_the_fetched_candles():
    from dmr_console import strategyviews as S

    async with running_console(kline_api()) as h:
        await open_kline(h)
        await h.wait_until(lambda: h.text("kline-kpi-close-value") != "—", "行情摘要")
        assert [h.text(f"kline-kpi-{k}-value") for k in ("close", "change", "high", "low")] == ["107", "+7.00%", "110", "95"]
        assert "dmr-val--up" in h.element("kline-kpi-change-value").classes
        assert h.text("kline-kpi-change-sub") == "首根开盘 100"
        view = S.market_summary(make_candles(), tz=h.console.tz)
        assert h.text("kline-kpi-close-sub") == view.last_time
        assert h.text("kline-market-note").startswith("按已取的 6 根已收盘 K 线计算；")
        # 近期成交：/candles 的 trades
        assert h.has("kline-trade-0") and not h.has("kline-trade-1")
        assert (h.text("kline-trade-open-0"), h.text("kline-trade-close-0")) == ("101", "104")
        # 样例里两段止损都已结束：没有当前止损
        assert h.has("kline-stops-none") and not h.has("kline-stop-0")


async def test_the_current_stop_of_an_open_position_is_drawn_to_the_latest_candle():
    """遗留 #12（P-18d）：to_ms 为空的止损段以前被跳过；现在画到最新一根 K 线，止损摘要列出它。"""
    from dmr_console.tradeviews import kline_option

    stops = make_candles()["stops"] + [OPEN_STOP]
    assert len([s for s in kline_option(make_candles(stops=stops), tz=UTC7)["series"] if s["type"] == "line"]) == 3  # v2：DMR + 2 段
    async with running_console(kline_api(stops=stops)) as h:
        await open_kline(h)
        options = h.element("kline-chart").options
        lines = {s["name"]: s for s in options["series"] if s["type"] == "line"}
        assert set(lines) == {"DMR", "止损 1", "止损 2", "止损 3"}
        start, end = lines["止损 3"]["data"]
        assert end[0] == options["xAxis"][0]["data"][-1] and start[1] == end[1] == 99.5  # 画到最新一根，价位不变
        assert lines["止损 3"]["lineStyle"]["type"] == "dashed"
        assert h.text("kline-summary") == "K 线 6 根 · 开仓标记 1 个 · 平仓标记 1 个 · 止损线 3 段"
        assert h.text("kline-stop-price-0") == "99.5" and not h.has("kline-stops-none")


async def test_this_symbols_positions_and_the_held_symbol_quick_picks():
    from dmr_console import riskviews as R

    api = kline_api()
    api.set("positions", [make_position(id=7), make_position(id=8, symbol="ETHUSDT", status="closed")])
    api.set("positions_external", [make_position(id=9, symbol="SOLUSDT", status="pending", ownership="none",
                                                 protection_state="none", stop_price=None)])
    async with running_console(api) as h:
        await open_kline(h)
        await h.wait_until(lambda: h.has("kline-pos-0"), "本合约持仓")
        assert not h.has("kline-pos-1")  # 只列 BTCUSDT 未平的仓
        expected = R.fmt_ratio(R.distance("LONG", "60100", "58000"))
        assert h.text("kline-pos-distance-0") == expected and "dmr-val--danger" in h.element("kline-pos-distance-0").classes
        assert h.text("kline-pos-pnl-0") == "+1.00" and "dmr-val--up" in h.element("kline-pos-pnl-0").classes
        # 有持仓的品种（已平的 ETHUSDT 不算），一点即切
        assert h.has("kline-quick-BTCUSDT") and h.has("kline-quick-SOLUSDT") and not h.has("kline-quick-ETHUSDT")
        h.click("kline-quick-SOLUSDT")
        await h.wait_until(lambda: _query(api)[-1].get("symbol") == "SOLUSDT", "按快捷合约重新请求")
        assert h.element("kline-symbol").value == "SOLUSDT" and _query(api)[-1].get("tf") == "15m"
        # 切过去后列 SOLUSDT 的待确认仓（来自 /positions/external）：没有止损，距止损为破折号
        await h.wait_until(lambda: h.has("kline-pos-0") and h.text("kline-pos-distance-0") == "—", "SOLUSDT 的待确认仓")
        assert not h.has("kline-pos-1") and h.text("kline-chart-panel-title") == "SOLUSDT · 15 分钟"


async def test_candle_colours_follow_the_up_down_habit_and_rebuild_on_switch():
    from dmr_console.components.theme import updown_colors

    async with running_console(kline_api()) as h:
        await open_kline(h)
        up, down = updown_colors("global", None)
        assert _candle_colours(h.element("kline-chart").options)["color"] == up
        h.click("updown-cn")
        await h.wait_until(lambda: _candle_colours(h.element("kline-chart").options).get("color") == down, "红涨绿跌后整张重建")
        assert _candle_colours(h.element("kline-chart").options)["color0"] == up


async def test_quick_picks_are_disabled_when_the_kernel_is_lost():
    api = kline_api()
    api.set("positions", [make_position(id=7)])
    async with running_console(api) as h:
        await open_kline(h)
        await h.wait_until(lambda: h.has("kline-quick-BTCUSDT") and h.enabled("kline-quick-BTCUSDT"), "快捷按钮可点")
        api.fail_all(lost("timeout"))
        api.set("candles", lost("timeout"))  # fail_all 不含 K 线：K 线也拉不到才算失联
        h.advance(60)
        await h.wait_until(lambda: h.has("banner-lost"), "失联横幅")
        await h.wait_until(lambda: not h.enabled("kline-quick-BTCUSDT") and not h.enabled("btn-kline-load"), "失联时禁用")
        api.heal()  # heal 清掉全部脚本：持仓与 K 线重新设上
        api.set("candles", make_candles())
        api.set("positions", [make_position(id=7)])
        h.advance(60)
        await h.wait_until(lambda: h.has("kline-quick-BTCUSDT") and h.enabled("kline-quick-BTCUSDT"), "恢复后可用")


async def test_the_side_panels_show_skeletons_until_the_candles_arrive():
    import asyncio as _asyncio

    gate = _asyncio.Event()

    async def slow_candles(*_args, **_query):
        await gate.wait()
        return make_candles()

    api = FakeKernelClient()
    api.set("candles", slow_candles)
    async with running_console(api) as h:
        await h.login()
        await h.goto("/kline", "kline-title")
        await h.wait_until(lambda: h.has("kline-trades-loading") and h.has("kline-stops-loading"), "骨架")
        assert h.text("kline-empty") == "加载中…" and h.text("kline-kpi-close-value") == "—"
        gate.set()
        await h.wait_until(lambda: h.has("kline-chart") and not h.has("kline-stops-loading") and h.has("kline-stops-none"), "到齐")


async def test_kernel_errors_show_verbatim_and_the_side_panels_explain_why_they_are_empty():
    api = FakeKernelClient()
    api.set("candles", KernelError(422, "invalid", "不支持的周期"))
    api.set("positions", KernelError(503, "unavailable", "账本暂时读不到"))
    async with running_console(api) as h:
        await h.login()
        await h.goto("/kline", "kline-title")
        await h.wait_until(lambda: "不支持的周期" in h.text("kline-error"), "错误原因")
        await h.wait_until(lambda: h.has("kline-positions-error"), "持仓的错误原因")
        assert "账本暂时读不到" in h.text("kline-positions-error")
        assert "dmr-kernel-text" in h.element("kline-positions-error").classes


async def test_the_page_in_english_has_no_chinese_outside_kernel_text():
    stops = make_candles()["stops"] + [OPEN_STOP]
    api = kline_api(stops=stops)
    api.set("positions", [make_position(id=7, stop_note="手动设置的止损")])
    api.set("positions_external", [make_position(id=9, symbol="SOLUSDT", status="pending", ownership="none",
                                                 protection_state="none", stop_price=None)])
    async with running_console(api) as h:
        await h.login()
        h.click("locale-en-US")
        await h.wait_until(lambda: h.has("nav-overview") and h.text("nav-overview") == "Overview", "英文")
        await h.goto("/kline", "kline-title")
        await h.wait_until(lambda: h.has("kline-chart") and h.has("kline-pos-0") and h.has("kline-stop-0"), "英文页面搭好")
        assert h.text("kline-title") == "Chart" and h.text("btn-refresh") == "Refresh" and h.text("btn-kline-load") == "View"
        assert h.element("kline-symbol").props["label"] == "Symbol" and h.element("kline-tf").props["label"] == "Timeframe"
        assert h.text("kline-kpi-change-sub") == "First open 100" and h.user.client.title == "Chart · DMR Console"
        leaks = [t for t in _page_texts(h) if CJK.search(t)]
        assert leaks == [], leaks
        # 内核原文照旧：止损说明原样显示，并标了 lang=zh-CN
        notes = [e for e in h.element("kline-pos-0").descendants() if getattr(e, "text", "") and "手动设置的止损" in e.text]
        assert notes and all(_kernel(e) for e in notes)

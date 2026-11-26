"""K 线页（v2-#19 热修）：内核不监控的合约也画最新的连续一段；内核补不了时在图表上方如实提示。

页面在 NiceGUI 的用户模拟里跑，内核换成 ``kline_kit.KernelModel``（按内核 ``/candles`` 的读法造响应）。手动时钟不走，
所以只有用例推进时钟之后页面才会再轮询一次；每次推进之后等一次基础请求出现再断言。

评审之后补的（文件后半）：1 小时周期、数据的周期与查询的周期不同、回到本页时第一次拉取失败、「更早的没有画出 / 没补到」
的说明、换合约时标题跟着图上的数据走。第二轮评审之后补的（文件末尾）：换合约的拉取在途时图表重画、持仓面板重画，
图表的说明文字与「当前持仓」仍是图上那个合约的。
"""
from __future__ import annotations

import asyncio

from console_kit import START_MS, FakeKernelClient, lost, make_position
from dmr_console import candlerun as K
from dmr_console.client import KernelError
from dmr_console.fmt import fmt_minute
from kline_kit import HOUR, STEP, KernelModel, newest_closed, span, stale_ledger
from test_console_v3_kline import CJK, _page_texts
from ui_kit import UTC7, running_console

NEWEST = newest_closed(START_MS)
FRESH = span(NEWEST - 97 * STEP, 98)  # 内核补得出来的最新一段
OLD_RUN = stale_ledger()[120:]  # 账本里旧数据的最后一段连续 K 线（180 根，最新一根在四天前）
NOTICE = "K 线数据截至 {time} 这一根，之后没有取到新的 K 线；图上不是最新行情。"
GAP_NOTE = "只画出最新的连续一段：更早的 K 线与它之间有缺口，没有画出。"
RETRY_NOTE = "向内核补取 K 线没有成功，图上只有手上连续的这一段；稍后会自动再试。"
HOUR_NEWEST = newest_closed(START_MS, HOUR)


async def open_kline(h) -> None:
    await h.login()
    await h.goto("/kline", "kline-title")
    await h.wait_until(lambda: h.has("kline-chart"), "图表出现")


async def next_poll(h, model: KernelModel, seconds: float) -> None:
    """推进时钟并等页面按新时刻轮询完一次：这一次的结果已入库（``fetched_ms`` 是新时刻），随后的界面刷新也跑过了。"""
    controller = h.console.service.controller_for(h.browser_id())
    h.advance(seconds)
    await h.wait_until(lambda: controller.fetched_ms.get("candles") == h.clock.now_ms(), "下一次轮询")
    await asyncio.sleep(0.15)  # 轮询之后紧跟一次界面刷新（测试里的刷新间隔是 0.03 秒）


def labels(h) -> list[str]:
    return h.element("kline-chart").options["xAxis"][0]["data"]


def series(h) -> dict:
    return {s["name"]: s for s in h.element("kline-chart").options["series"]}


def chart_subtitle(h) -> str:
    (label,) = [e for e in h.element("kline-chart-panel").descendants() if "dmr-panel__sub" in e.classes]
    return label.text


def notice(h) -> str | None:
    """陈旧提示的文字；提示隐藏着（用户模拟查不到隐藏的元素）就是 None。"""
    return h.text("kline-stale") if h.has("kline-stale") else None


def gap(h) -> str | None:
    """「更早的没有画出 / 没补到」那一行的文字；隐藏着就是 None。"""
    return h.text("kline-gap") if h.has("kline-gap") else None


def minutes(times: list[int]) -> list[str]:
    return [fmt_minute(t, UTC7) for t in times]


async def test_an_unmonitored_symbol_shows_the_latest_contiguous_candles_and_no_notice():
    api = FakeKernelClient()
    async with running_console(api) as h:
        model = KernelModel(h.clock, ledger=stale_ledger())
        # 旧数据范围里的一笔成交、一段已结束的止损：基础请求会带回来，但不在所示范围里，不画也不计；未结束的止损照画
        model.trades = [{"position_id": 1, "side": "LONG", "open_ms": OLD_RUN[10], "open_price": "101", "close_ms": OLD_RUN[20],
                         "close_price": "104", "exit_reason": "stop"}]
        model.stops = [{"position_id": 1, "price": "98", "from_ms": OLD_RUN[10], "to_ms": OLD_RUN[20]},
                       {"position_id": 2, "price": "99.5", "from_ms": OLD_RUN[30], "to_ms": None}]
        api.set("candles", model)
        await open_kline(h)
        await h.wait_until(lambda: labels(h) == minutes(FRESH), "最新的连续一段")
        assert len(model.more()) == 1 and model.requests[1][1] == {"symbol": "BTCUSDT", "tf": "15m", "limit": 1000}
        assert chart_subtitle(h) == f"98 根已收盘 K 线 · {fmt_minute(FRESH[0], UTC7)} – {fmt_minute(FRESH[-1], UTC7)}"
        assert h.text("kline-market-note").startswith("按已取的 98 根已收盘 K 线计算；")
        assert h.text("kline-kpi-close-sub") == fmt_minute(FRESH[-1], UTC7)
        dmr = series(h)["DMR"]["data"]
        assert len(dmr) == 98 and dmr[:12] == [None] * 12 and all(value is not None for value in dmr[12:])  # 洞后面的前 12 根为空
        assert series(h)["开仓"]["data"] == [] and series(h)["平仓"]["data"] == []
        assert h.text("kline-summary") == "K 线 98 根 · 开仓标记 0 个 · 平仓标记 0 个 · 止损线 1 段"
        assert h.has("kline-trades-empty") and not h.has("kline-trade-0")
        assert h.text("kline-stop-price-0") == "99.5" and not h.has("kline-stop-1")
        start, end = series(h)["止损 1"]["data"]
        assert (start[0], end[0]) == (labels(h)[0], labels(h)[-1])  # 未结束的止损：从所示首根画到最新一根
        assert notice(h) is None
        # 为什么不是 200 根：一行平常的说明（不是警示），在陈旧提示与图表面板之间
        line = h.element("kline-gap")
        assert line.visible and line.text == GAP_NOTE and "dmr-reason" in line.classes and "dmr-reason-warn" not in line.classes
        order = [e.id for e in line.parent_slot.children]
        assert order.index(h.element("kline-error").id) < order.index(line.id)
        assert line.id < min(e.id for e in h.element("kline-chart-panel").descendants(include_self=True))
        # 同一根 K 线里继续轮询：不再加大；下一根收盘 90 秒后正好再要一次，图表跟上
        for _ in range(3):
            await next_poll(h, model, 60)
        assert len(model.more()) == 1 and labels(h) == minutes(FRESH)
        await next_poll(h, model, 310)  # +490 秒
        await h.wait_until(lambda: labels(h)[-1] == fmt_minute(NEWEST + STEP, UTC7), "新的一根")
        assert len(model.more()) == 2 and len(labels(h)) == 98 and notice(h) is None


async def test_a_notice_near_the_chart_says_so_when_the_kernel_cannot_bring_newer_candles():
    api = FakeKernelClient()
    async with running_console(api) as h:
        models = {"BTCUSDT": KernelModel(h.clock, ledger=stale_ledger(), exchange=False),
                  "ETHUSDT": KernelModel(h.clock, ledger=span(NEWEST - 299 * STEP, 300), monitored=True)}
        api.set("candles", lambda token, **query: models[query["symbol"]](token, **query))
        model = models["BTCUSDT"]
        await open_kline(h)
        await h.wait_until(lambda: notice(h) is not None, "陈旧提示")
        stale = h.element("kline-stale")
        assert stale.visible and stale.text == NOTICE.format(time=fmt_minute(OLD_RUN[-1], UTC7))
        assert "dmr-reason-warn" in stale.classes and "dmr-reason" in stale.classes and stale.props["role"] == "status"
        assert labels(h) == minutes(OLD_RUN)  # 手上最新的连续一段；洞之前的不画
        assert chart_subtitle(h).startswith("180 根已收盘 K 线 · ") and chart_subtitle(h).endswith(fmt_minute(OLD_RUN[-1], UTC7))
        assert h.element("page-header-updated").visible and h.text("page-header-updated")  # 页头的更新时间照旧，不再是唯一信号
        # 提示在错误行与图表面板之间
        order = [e.id for e in h.element("kline-stale").parent_slot.children]
        assert order.index(h.element("kline-error").id) < order.index(stale.id)
        assert stale.id < min(e.id for e in h.element("kline-chart-panel").descendants(include_self=True))
        # 加大请求按退避重试：30 秒内不再要，满 60 秒才再要一次
        assert len(model.more()) == 1
        await next_poll(h, model, 30)
        assert len(model.more()) == 1
        await next_poll(h, model, 30)
        assert len(model.more()) == 2 and notice(h) == NOTICE.format(time=fmt_minute(OLD_RUN[-1], UTC7))
        # 内核又补得出来了：下一次到期就画上最新的一段，提示消失
        model.exchange = True
        await next_poll(h, model, 120)
        await h.wait_until(lambda: labels(h) == minutes(FRESH), "补到了")
        await h.wait_until(lambda: notice(h) is None, "提示消失")
        # 再坏掉、然后切到健康的合约：提示跟着所画的合约走
        model.exchange = False
        await next_poll(h, model, 900 + 400)
        await next_poll(h, model, 200)
        await h.wait_until(lambda: notice(h) is not None, "又落后了")
        assert notice(h) == NOTICE.format(time=fmt_minute(FRESH[-1], UTC7))
        h.element("kline-symbol").set_value("ETHUSDT")
        h.click("btn-kline-load")
        assert gap(h) == GAP_NOTE  # 所示的是洞后面的 98 根
        await h.wait_until(lambda: h.text("kline-chart-panel-title") == "ETHUSDT · 15 分钟" and len(labels(h)) == 200, "切到健康的合约")
        await h.wait_until(lambda: notice(h) is None and gap(h) is None, "提示消失")
        assert models["ETHUSDT"].more() == []


async def test_a_healthy_series_never_shows_the_notice_and_time_alone_can_bring_it_up():
    api = FakeKernelClient()
    async with running_console(api) as h:
        model = KernelModel(h.clock, ledger=span(NEWEST - 299 * STEP, 300), monitored=True)
        api.set("candles", model)
        await open_kline(h)
        assert len(labels(h)) == 200 and labels(h)[-1] == fmt_minute(NEWEST, UTC7)
        for _ in range(12):  # 一个小时，每 5 分钟看一次：健康的序列从不提示、从不加大
            await next_poll(h, model, 300)
            assert notice(h) is None
        await h.wait_until(lambda: labels(h)[-1] == fmt_minute(newest_closed(h.clock.now_ms()), UTC7), "跟上了最新一根")
        assert model.more() == [] and len(labels(h)) == 200 and gap(h) is None
        # 内核不再监控它、交易所也取不到：数据不再变，只是时间过去——下一根收盘 180 秒后提示自己出现
        model.monitored, model.exchange = False, False
        last = max(model.ledger)
        await next_poll(h, model, (last + 2 * STEP + 179_000 - h.clock.now_ms()) / 1000)
        h.advance(0.5)
        await h.wait_until(lambda: len(model.more()) >= 1, "先试着补")
        await asyncio.sleep(0.15)
        assert notice(h) is None  # 还差半秒：正好落后一根的这一小会儿不提示
        h.advance(0.5)
        await h.wait_until(lambda: notice(h) is not None, "到点了")
        assert notice(h) == NOTICE.format(time=fmt_minute(last, UTC7))
        assert len(labels(h)) == 200 and labels(h)[-1] == fmt_minute(last, UTC7)


async def test_coming_back_to_the_page_does_not_flash_the_notice_over_the_previous_data():
    """本会话上次留下的数据已经很旧：回到本页时先画着它，第一次拉取有结果之前不提示；有了结果再照实判断。"""
    api = FakeKernelClient()
    async with running_console(api) as h:
        model = KernelModel(h.clock, ledger=stale_ledger())
        gate = asyncio.Event()
        gate.set()

        async def gated(token, **query):
            await gate.wait()
            return model(token, **query)

        api.set("candles", gated)
        await open_kline(h)
        await h.wait_until(lambda: labels(h) == minutes(FRESH), "最新的连续一段")
        await h.goto("/", "chip-gate")
        h.advance(1500)  # 离开 25 分钟（会话闲置 30 分钟才过期）：别的页面不拉 K 线，图上那份数据已经落后
        assert K.behind(FRESH[-1], "15m", h.clock.now_ms())
        gate.clear()
        await h.goto("/kline", "kline-title")
        await h.wait_until(lambda: h.has("kline-chart"), "先画着上次的数据")
        await asyncio.sleep(0.3)  # 过了好几个刷新周期，拉取还没回来
        assert labels(h) == minutes(FRESH) and notice(h) is None
        gate.set()
        await h.wait_until(lambda: labels(h)[-1] == fmt_minute(newest_closed(h.clock.now_ms()), UTC7), "换上最新的")
        await asyncio.sleep(0.15)
        assert notice(h) is None and len(labels(h)) == 98
        # 同样离开再回来，这次内核补不了：拉取有了结果之后提示才出现
        await h.goto("/", "chip-gate")
        h.advance(1500)
        model.exchange = False
        shown = fmt_minute(newest_closed(h.clock.now_ms() - 1_500_000), UTC7)  # 25 分钟前那次画的最新一根
        gate.clear()
        await h.goto("/kline", "kline-title")
        await h.wait_until(lambda: h.has("kline-chart"), "先画着上次的数据")
        await asyncio.sleep(0.3)
        assert notice(h) is None and labels(h)[-1] == shown
        gate.set()
        await h.wait_until(lambda: notice(h) is not None, "有了结果：如实提示")
        assert notice(h).startswith(f"K 线数据截至 {shown} 这一根")


async def test_the_notice_in_english_has_no_chinese():
    api = FakeKernelClient()
    async with running_console(api) as h:
        model = KernelModel(h.clock, ledger=stale_ledger(), exchange=False)
        api.set("candles", model)
        await h.login()
        h.click("locale-en-US")
        await h.wait_until(lambda: h.has("nav-overview") and h.text("nav-overview") == "Overview", "英文")
        await h.goto("/kline", "kline-title")
        await h.wait_until(lambda: h.has("kline-chart") and h.has("kline-stale"), "英文页面与提示")
        assert h.element("kline-stale").text == (f"Candle data ends with the {fmt_minute(OLD_RUN[-1], UTC7)} candle; no newer candles "
                                                 "could be fetched, so the chart is not up to date.")
        assert gap(h) == ("Only the latest unbroken run of candles is drawn; earlier candles are separated from it by a gap "
                          "and are not shown.")
        leaks = [t for t in _page_texts(h) if CJK.search(t)]
        assert leaks == [], leaks


# ================================================================== 评审之后补的（evidence/V3/KLINE-FIX/review-findings.json）

async def switch(h, *, symbol: str | None = None, tf: str | None = None) -> None:
    if symbol is not None:
        h.element("kline-symbol").set_value(symbol)
    if tf is not None:
        h.element("kline-tf").set_value(tf)
    h.click("btn-kline-load")


async def test_hourly_candles_use_hourly_thresholds_healthy_never_notices_stale_does():
    api = FakeKernelClient()
    async with running_console(api) as h:
        models = {"15m": KernelModel(h.clock, ledger=span(NEWEST - 299 * STEP, 300), monitored=True),
                  "1h": KernelModel(h.clock, tf="1h", ledger=span(HOUR_NEWEST - 299 * HOUR, 300, HOUR), monitored=True)}
        api.set("candles", lambda token, **query: models[query["tf"]](token, **query))
        await open_kline(h)
        await switch(h, tf="1h")
        await h.wait_until(lambda: h.text("kline-chart-panel-title") == "BTCUSDT · 1 小时" and len(labels(h)) == 200, "1 小时")
        for _ in range(30):  # 两个半小时，每 5 分钟看一次：最新一根开盘已过去 1～2 小时是 1 小时周期的常态，不提示、不加大
            await next_poll(h, models["1h"], 300)
            assert notice(h) is None and gap(h) is None
        assert labels(h)[-1] == fmt_minute(newest_closed(h.clock.now_ms(), HOUR), UTC7) and models["1h"].more() == []
        # 内核不再监控它、交易所也取不到：下一根（1 小时的）收盘 180 秒后才提示
        model = models["1h"]
        model.monitored, model.exchange = False, False
        last = max(model.ledger)
        await next_poll(h, model, (last + 2 * HOUR + 179_000 - h.clock.now_ms()) / 1000)
        assert notice(h) is None and len(model.more()) >= 1  # 先试着补过了；还差一秒
        await next_poll(h, model, 1)
        await h.wait_until(lambda: notice(h) is not None, "1 小时周期的陈旧提示")
        assert notice(h) == NOTICE.format(time=fmt_minute(last, UTC7)) and len(labels(h)) == 200


async def test_the_notice_and_the_title_follow_the_timeframe_of_the_data_on_screen_not_of_a_failed_query():
    api = FakeKernelClient()
    async with running_console(api) as h:
        model = KernelModel(h.clock, tf="1h", ledger=span(HOUR_NEWEST - 299 * HOUR, 300, HOUR), monitored=True)

        def answer(token, **query):
            if (query["symbol"], query["tf"]) != ("BTCUSDT", "1h"):
                raise KernelError(422, "invalid", "未知合约")
            return model(token, **query)

        api.set("candles", answer)
        await h.login()
        await h.goto("/kline", "kline-title")
        await h.wait_until(lambda: "未知合约" in h.text("kline-error"), "15 分钟的查询失败")
        await switch(h, tf="1h")
        await h.wait_until(lambda: h.has("kline-chart") and len(labels(h)) == 200, "1 小时的数据")
        await asyncio.sleep(0.15)
        assert K.behind(HOUR_NEWEST, "15m", h.clock.now_ms()) and not K.behind(HOUR_NEWEST, "1h", h.clock.now_ms())
        assert notice(h) is None and h.text("kline-chart-panel-title") == "BTCUSDT · 1 小时"
        # 图上是 1 小时的数据，再查一个出错的 15 分钟合约：图、标题、提示都还是图上那份数据的
        await switch(h, symbol="FOOUSDT", tf="15m")
        await h.wait_until(lambda: "未知合约" in h.text("kline-error"), "错误行")
        colour = series(h)["K线"]["itemStyle"]["color"]
        h.click("updown-cn")  # 换涨跌色习惯会整张重画：重画时也要按图上数据的周期判断
        await h.wait_until(lambda: series(h)["K线"]["itemStyle"]["color"] != colour, "重画")
        await asyncio.sleep(0.15)
        assert len(labels(h)) == 200 and notice(h) is None
        assert h.text("kline-chart-panel-title") == "BTCUSDT · 1 小时"


async def test_coming_back_to_the_page_shows_the_notice_when_the_first_fetch_fails():
    """回到本页、图上先画着本会话上次留下的旧数据，而第一次拉取就失败了：有了结果（哪怕是失败）就要照实提示。"""
    api = FakeKernelClient()
    async with running_console(api) as h:
        model = KernelModel(h.clock, ledger=stale_ledger())
        api.set("candles", model)
        await open_kline(h)
        await h.wait_until(lambda: labels(h) == minutes(FRESH), "最新的连续一段")
        await h.goto("/", "chip-gate")
        h.advance(1500)
        api.set("candles", KernelError(503, "unavailable", "行情暂时读不到"))
        await h.goto("/kline", "kline-title")
        await h.wait_until(lambda: h.has("kline-chart") and "行情暂时读不到" in h.text("kline-error"), "第一次拉取失败")
        await h.wait_until(lambda: notice(h) is not None, "照实提示")
        assert notice(h) == NOTICE.format(time=fmt_minute(FRESH[-1], UTC7)) and labels(h) == minutes(FRESH)


async def test_a_short_chart_says_why_and_warns_when_fetching_more_failed():
    api = FakeKernelClient()
    async with running_console(api) as h:
        models = {"BTCUSDT": KernelModel(h.clock, ledger=stale_ledger() + span(NEWEST - 2 * STEP, 3), monitored=True),  # 刚重新监控
                  "ETHUSDT": KernelModel(h.clock, ledger=span(NEWEST - 299 * STEP, 300), monitored=True),
                  "SOLUSDT": KernelModel(h.clock)}  # 账本里没有它：内核补的 98 根就是全部
        api.set("candles", lambda token, **query: models[query["symbol"]](token, **query))
        model = models["BTCUSDT"]
        model.fail_more = lost("timeout")  # 加大请求超时
        await open_kline(h)
        await h.wait_until(lambda: gap(h) is not None, "说明行")
        # 图上只有洞后面的 3 根、DMR 全空：警示样式的一行说明原因；它不是陈旧（3 根是新的），也不是内核的错误
        line = h.element("kline-gap")
        assert line.text == RETRY_NOTE and "dmr-reason-warn" in line.classes and "dmr-reason" in line.classes
        assert labels(h) == minutes(span(NEWEST - 2 * STEP, 3)) and series(h)["DMR"]["data"] == [None] * 3
        assert notice(h) is None and h.text("kline-error") == "" and chart_subtitle(h).startswith("3 根已收盘 K 线 · ")
        assert not h.console.service.controller_for(h.browser_id()).link.status.lost
        await next_poll(h, model, 30)
        assert gap(h) == RETRY_NOTE and len(model.more()) == 1
        # 重试成功：98 根，说明变回平常的一行
        model.fail_more = None
        await next_poll(h, model, 30)
        await h.wait_until(lambda: len(labels(h)) == 98, "补到了")
        await h.wait_until(lambda: gap(h) == GAP_NOTE, "平常的说明")
        assert "dmr-reason-warn" not in h.element("kline-gap").classes and len(model.more()) == 2
        # 健康的合约、内核本来就只有这些的合约：没有说明
        await switch(h, symbol="ETHUSDT")
        await h.wait_until(lambda: h.text("kline-chart-panel-title") == "ETHUSDT · 15 分钟" and len(labels(h)) == 200, "健康的合约")
        await h.wait_until(lambda: gap(h) is None, "说明消失")
        await switch(h, symbol="SOLUSDT")
        await h.wait_until(lambda: h.text("kline-chart-panel-title") == "SOLUSDT · 15 分钟" and len(labels(h)) == 98, "只有 98 根的合约")
        await asyncio.sleep(0.15)
        assert gap(h) is None and notice(h) is None


async def test_the_retry_line_in_english_has_no_chinese():
    api = FakeKernelClient()
    async with running_console(api) as h:
        model = KernelModel(h.clock, ledger=stale_ledger() + span(NEWEST - 2 * STEP, 3), monitored=True)
        model.fail_more = lost("timeout")
        api.set("candles", model)
        await h.login()
        h.click("locale-en-US")
        await h.wait_until(lambda: h.has("nav-overview") and h.text("nav-overview") == "Overview", "英文")
        await h.goto("/kline", "kline-title")
        await h.wait_until(lambda: h.has("kline-chart") and h.has("kline-gap"), "英文页面与说明")
        assert gap(h) == ("Fetching more candles from the kernel did not succeed, so the chart shows only the unbroken run on hand; "
                          "it will be retried automatically.")
        leaks = [t for t in _page_texts(h) if CJK.search(t)]
        assert leaks == [], leaks


async def test_switching_symbols_never_puts_the_new_title_over_the_previous_symbols_candles():
    """换合约的那一刻，上一个合约的拉取还在途中：它迟到的结果先入库。标题、图表的说明文字、本合约持仓都跟着图上的数据走，
    等新合约的数据到了才一起换。"""
    api = FakeKernelClient()
    async with running_console(api) as h:
        models = {"BTCUSDT": KernelModel(h.clock, ledger=span(NEWEST - 299 * STEP, 300), monitored=True),  # 200 根
                  "ETHUSDT": KernelModel(h.clock)}  # 98 根
        gates = {"BTCUSDT": asyncio.Event(), "ETHUSDT": asyncio.Event()}
        gates["BTCUSDT"].set()

        async def gated(token, **query):
            await gates[query["symbol"]].wait()
            return models[query["symbol"]](token, **query)

        api.set("candles", gated)
        await open_kline(h)
        assert h.text("kline-chart-panel-title") == "BTCUSDT · 15 分钟" and len(labels(h)) == 200
        controller = h.console.service.controller_for(h.browser_id())
        gates["BTCUSDT"].clear()
        before = len(api.calls_of("candles"))
        h.advance(5)
        await h.wait_until(lambda: len(api.calls_of("candles")) == before + 1, "BTCUSDT 的轮询在途中")
        await switch(h, symbol="ETHUSDT")  # 操作员换了合约
        await h.wait_until(lambda: controller.candles_query["symbol"] == "ETHUSDT", "查询参数已经换了")
        gates["BTCUSDT"].set()  # BTCUSDT 迟到的结果先入库；ETHUSDT 的还没回来
        await h.wait_until(lambda: len(api.calls_of("candles")) == before + 2, "ETHUSDT 的拉取在途中")
        samples = set()
        for _ in range(15):  # 好几个界面刷新周期
            await asyncio.sleep(0.02)
            samples.add((h.text("kline-chart-panel-title"), len(labels(h)), h.element("kline-chart").props["aria-label"]))
        assert samples == {("BTCUSDT · 15 分钟", 200, "K 线图：BTCUSDT 15 分钟")}, samples
        gates["ETHUSDT"].set()
        await h.wait_until(lambda: h.text("kline-chart-panel-title") == "ETHUSDT · 15 分钟", "新合约的数据到了")
        assert len(labels(h)) == 98 and h.element("kline-chart").props["aria-label"] == "K 线图：ETHUSDT 15 分钟"


# ================================================================== 第二轮独立评审之后补的（review-findings.json 的 round2）

def panel_subtitle(h, marker: str) -> str | None:
    """面板副标题的文字；隐藏着就是 None。"""
    (label,) = [e for e in h.element(marker).descendants() if "dmr-panel__sub" in e.classes]
    return label.text if label.visible else None


async def test_a_redraw_while_a_switch_is_in_flight_keeps_the_aria_label_and_the_positions_on_the_drawn_symbol():
    """与上一条同样的时序，但 BTCUSDT 迟到的结果里多了一根新 K 线（图表因此**重画**，此时查询参数已经是 ETHUSDT），随后切换
    涨跌色习惯又整张重画一次：面板标题、图表的说明文字（aria-label）、「当前持仓」都还是图上那个合约（BTCUSDT）的。"""
    api = FakeKernelClient()
    async with running_console(api) as h:
        models = {"BTCUSDT": KernelModel(h.clock, ledger=span(NEWEST - 299 * STEP, 300), monitored=True),
                  "ETHUSDT": KernelModel(h.clock)}
        gates = {"BTCUSDT": asyncio.Event(), "ETHUSDT": asyncio.Event()}
        gates["BTCUSDT"].set()

        async def gated(token, **query):
            await gates[query["symbol"]].wait()
            return models[query["symbol"]](token, **query)

        api.set("candles", gated)
        api.set("positions", [make_position()])  # 只有 BTCUSDT 有持仓
        await open_kline(h)
        await h.wait_until(lambda: h.has("kline-pos-0"), "BTCUSDT 的持仓")
        controller = h.console.service.controller_for(h.browser_id())
        drawn = labels(h)[-1]
        gates["BTCUSDT"].clear()
        before = len(api.calls_of("candles"))
        h.advance(5)
        await h.wait_until(lambda: len(api.calls_of("candles")) == before + 1, "BTCUSDT 的轮询在途中")
        await switch(h, symbol="ETHUSDT")
        await h.wait_until(lambda: controller.candles_query["symbol"] == "ETHUSDT", "查询参数已经换了")
        h.advance(405)  # BTCUSDT 新的一根在它迟到的回答生成之前入账
        gates["BTCUSDT"].set()
        await h.wait_until(lambda: len(api.calls_of("candles")) == before + 2, "ETHUSDT 的拉取在途中")
        await h.wait_until(lambda: labels(h)[-1] != drawn, "迟到的 BTCUSDT 结果重画了图表")
        assert labels(h)[-1] == fmt_minute(NEWEST + STEP, UTC7)

        def shown() -> tuple:
            return (h.text("kline-chart-panel-title"), h.element("kline-chart").props["aria-label"],
                    panel_subtitle(h, "kline-positions"), h.has("kline-pos-0"), len(labels(h)))

        want = ("BTCUSDT · 15 分钟", "K 线图：BTCUSDT 15 分钟", "BTCUSDT", True, 200)
        samples = {shown()}
        colour = series(h)["K线"]["itemStyle"]["color"]
        h.click("updown-cn")  # 换涨跌色习惯：整张重画
        await h.wait_until(lambda: series(h)["K线"]["itemStyle"]["color"] != colour, "重画")
        for _ in range(10):
            await asyncio.sleep(0.02)
            samples.add(shown())
        assert samples == {want}, samples
        gates["ETHUSDT"].set()
        await h.wait_until(lambda: h.text("kline-chart-panel-title") == "ETHUSDT · 15 分钟", "新合约的数据到了")
        await h.wait_until(lambda: panel_subtitle(h, "kline-positions") == "ETHUSDT", "持仓面板跟着换")
        assert h.element("kline-chart").props["aria-label"] == "K 线图：ETHUSDT 15 分钟" and len(labels(h)) == 98
        assert not h.has("kline-pos-0") and h.has("kline-positions-empty")


async def test_the_positions_panel_stays_on_the_drawn_symbol_when_positions_change_after_a_failed_query():
    """图上是 BTCUSDT；操作员查了一个内核不认的合约（图、标题不变）。随后持仓数据变了（标记价动了），「当前持仓」重画：
    列出的仍是图上那个合约的持仓，不是查询参数里那个合约的。"""
    api = FakeKernelClient()
    async with running_console(api) as h:
        model = KernelModel(h.clock, ledger=span(NEWEST - 299 * STEP, 300), monitored=True)

        def answer(token, **query):
            if query["symbol"] != "BTCUSDT":
                raise KernelError(422, "invalid", "未知合约")
            return model(token, **query)

        api.set("candles", answer)
        api.set("positions", [make_position(), make_position(id=2, symbol="ETHUSDT", mark_price="2000")])
        await open_kline(h)
        await h.wait_until(lambda: h.has("kline-pos-0"), "BTCUSDT 的持仓")
        await switch(h, symbol="ETHUSDT")
        await h.wait_until(lambda: "未知合约" in h.text("kline-error"), "错误行")
        controller = h.console.service.controller_for(h.browser_id())
        assert controller.candles_query["symbol"] == "ETHUSDT" and controller.candles_symbol == "BTCUSDT"
        api.set("positions", [make_position(mark_price="60555"), make_position(id=2, symbol="ETHUSDT", mark_price="2001")])
        version = controller.versions["positions"]
        h.advance(6)
        await h.wait_until(lambda: controller.versions["positions"] > version, "持仓刷新了")

        def row() -> list[str]:
            return [e.text for e in h.element("kline-pos-0").descendants() if getattr(e, "text", None)]

        await h.wait_until(lambda: h.has("kline-pos-0") and "60555" in row(), "持仓面板重画了")
        assert h.text("kline-chart-panel-title") == "BTCUSDT · 15 分钟" and panel_subtitle(h, "kline-positions") == "BTCUSDT"
        assert "2001" not in row() and not h.has("kline-pos-1")

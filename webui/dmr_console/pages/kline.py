"""K 线页：选合约与周期（15m / 1h）；ECharts 蜡烛图叠加 DMR 副图、进出场标记、止损线。数据来自内核的 ``GET /candles``。

版面（v3）：页头（标题、更新时间、「刷新」）→ 工具条（既有的合约、周期、查看；另有「有持仓的品种」一点即切）→ 图表面板 +
摘要栏（行情摘要、当前持仓、近期成交、止损摘要）。宽 ≥ 1280 摘要栏在图表右侧；更窄时排在图表下面（768 以上两列）。
摘要栏的数据：行情摘要、近期成交与当前止损取自本次的 ``/candles``；当前持仓取自 ``/positions`` 与 ``/positions/external``
（本页因此多拉这两部分，与持仓页同一套拉取）。口径见 ``strategyviews``，写在各面板的脚注里。

配色（v3）：蜡烛按涨跌色习惯（绿涨红跌 / 红涨绿跌）与明暗取 ``theme.updown_colors``，DMR 线与进出场标记取
``theme.chart_palette``；切换涨跌色习惯或主题都整张重建。止损线颜色与 v2 相同（显式深色时提亮）。

明暗（P-10）：操作员显式选了深色时，图表按深色主题字典重建、底板随页面表面色；选了浅色时用 ECharts 浅色默认、底板随页面
表面色（即白色）；跟随系统时服务端不知道浏览器明暗，图表保持白底板 + 浅色默认（§6.7.2）。ECharts 的主题只在初始化时生效，
所以每次切换都整张重建（缩放位置会回到默认）。

P-18d（v3）：未平仓持仓的当前止损段（``stops`` 里 ``to_ms`` 为空）以前被跳过，现在画到最新一根 K 线（``strategyviews.chart_data``）。

连续段与陈旧提示（v3 热修，遗留 v2-#19）：控制器给的 K 线已经是最新的连续一段（内核不监控的合约也会补上最新的，规则见
``candlerun``），图表与摘要栏照旧直接用。内核补不了、所示最新一根已经落后（``candlerun.behind``）时，图表面板上方出一行警示
（``STALE_TEXT``，标记 ``kline-stale``）；它每个刷新周期按时钟重新判断，数据没变、只是时间过去了也会出现。进页面后的
第一次拉取有结果之前不判断（图上可能还是本会话上次留下的数据，马上就会换掉）。

为什么不足要的根数（同一次热修，评审之后补）：所示这一段不足要的根数、而内核的回答里还有更早的 K 线没画出来时，警示行下面
出一行说明（标记 ``kline-gap``）：平常是 ``GAP_TEXTS`` 里「更早的 K 线与它之间有缺口」；这一段很短而加大请求没补到时是警示样式
的「补取没有成功，稍后再试」。由控制器的 ``candles_gap`` 给出（``candlerun.gap_note``）。

标题跟着图上的数据走（同上）：面板标题、图表的说明文字、「当前持仓」列的合约取已入库那份数据的合约与周期（控制器的
``candles_symbol``、``candles_tf``），不取查询参数——换合约的拉取还在途中、上一个合约迟到的结果先入库时，不会出现新合约的
标题配着旧合约的 K 线。还没有任何数据时才用查询参数。
"""
from __future__ import annotations

import copy

from fastapi.responses import RedirectResponse
from nicegui import ui

from dmr_console import candlerun as K
from dmr_console import engineviews as EV
from dmr_console import strategyviews as S
from dmr_console import tradeviews as T
from dmr_console.app import TITLE, ConsoleUi
from dmr_console.components import kit
from dmr_console.components.theme import ECHART_DARK_THEME, chart_palette, updown_colors
from dmr_console.fmt import fmt_minute
from dmr_console.i18n import N_, tr, trn
from dmr_console.pages.shell import Shell, enter

PARTS = ("state", "positions", "external")  # 当前持仓要用登记持仓与待确认/外部持仓
TIMEFRAMES = {"15m": N_("15 分钟"), "1h": N_("1 小时")}
EMPTY_TEXT = N_("（还没有这个合约的已收盘 K 线）")
SUBTITLE = N_("蜡烛图、DMR 副图、进出场标记与止损线（数据来自内核）")
# 所示最新一根已经落后时的警示；{time} 是它的开盘时间（与横轴标签、面板副标题的写法一致）
STALE_TEXT = N_("K 线数据截至 {time} 这一根，之后没有取到新的 K 线；图上不是最新行情。")
# 所示这一段不足要的根数时的说明（candlerun.gap_note 的两种结果）
GAP_TEXTS = {K.GAP: N_("只画出最新的连续一段：更早的 K 线与它之间有缺口，没有画出。"),
             K.GAP_RETRY: N_("向内核补取 K 线没有成功，图上只有手上连续的这一段；稍后会自动再试。")}
QUICK_LABEL = N_("有持仓的品种")  # 快捷切换按钮组的名字（不含「合约」：e2e 用 get_by_label("合约") 找合约输入框）
TRADE_ROWS = 5
# 只含样式键的深合并（裁定 12②）：开仓、平仓散点加大并加白描边，止损线加粗。不增删系列、图例、提示格式与数据。
MARKER_STYLE = {"symbolSize": 16, "itemStyle": {"borderColor": "#ffffff", "borderWidth": 1.5}}
STOP_LINE_STYLE = {"lineStyle": {"width": 2.5}}
# P-10：显式深色时止损线（与它在提示框里的圆点）提亮为 #ef9a9a（对 v3 深色表面 #121821 为 9.2:1）：
# 原色 #c62828 只在白底板上够用（5.62:1）。仍是虚线、加粗，浅色与跟随系统不变。
DARK_STOP_LINE_STYLE = {"lineStyle": {"color": "#ef9a9a"}, "itemStyle": {"color": "#ef9a9a"}}
# v3：图例放到图表顶部（主图上方本就留了 48px）。ECharts 6 默认把图例放在底部，图表矮时（1024×768、手机）会压住副图的时间
# 标签。只改位置：图例的条目、文字与先后都不变。
LEGEND_STYLE = {"legend": {"top": 8}}


def _merge_style(target: dict, patch: dict) -> None:
    for key, value in patch.items():
        if isinstance(value, dict):
            if not isinstance(target.get(key), dict):
                target[key] = {}
            _merge_style(target[key], value)
        else:
            target[key] = value


def styled_option(option: dict, *, dark: bool = False) -> dict:
    """在 ``T.kline_option`` 的返回值上按系列已有的 type 与 name 定位，只写样式键：散点系列（开仓、平仓）用 MARKER_STYLE；
    不在图例里的折线系列（即「止损 N」，图例只列 K线、DMR、开仓、平仓）用 STOP_LINE_STYLE，显式深色时再加 DARK_STOP_LINE_STYLE；
    图例位置用 LEGEND_STYLE（v3）。"""
    legend = option.get("legend", {}).get("data", [])
    _merge_style(option, LEGEND_STYLE)
    for series in option.get("series", []):
        if series.get("type") == "scatter":
            _merge_style(series, MARKER_STYLE)
        elif series.get("type") == "line" and series.get("name") not in legend:
            _merge_style(series, STOP_LINE_STYLE)
            if dark:
                _merge_style(series, DARK_STOP_LINE_STYLE)
    return option


def chart_look(dark: bool | None) -> tuple[dict | None, str]:
    """按页面明暗给图表的主题字典与容器类名（P-10）：深色 → 深色主题 + 表面色底板；浅色 → ECharts 默认 + 表面色底板；
    跟随系统（None）→ ECharts 默认 + 白底板（现状）。"""
    theme = copy.deepcopy(ECHART_DARK_THEME) if dark is True else None
    return theme, "w-full dmr-chart-surface" + ("" if dark is None else " dmr-chart-themed")


def kline_palette(updown: str, dark: bool | None) -> dict[str, str]:
    """K 线的系列配色（v3）：蜡烛涨跌色按习惯与明暗（与 ``--dmr-up / --dmr-down`` 同值），DMR 线 chart-1、开仓 chart-5、
    平仓 chart-3。跟随系统时按浅色取值（图表是白底板）。止损线不在这里（颜色与 v2 相同，见 ``styled_option``）。"""
    up, down = updown_colors(updown, dark)
    chart = chart_palette(dark)
    return {"up": up, "down": down, "dmr": chart[0], "entry": chart[4], "exit": chart[2]}


def held_symbols(registered: object, external: object) -> list[str]:
    """有未平持仓的合约（登记持仓与待确认/外部，去重、按字母序）：工具条的快捷切换。"""
    names = set()
    for items in (registered, external):
        for row in items if isinstance(items, list) else []:
            name = row.get("symbol") if isinstance(row, dict) and row.get("status") != "closed" else None
            if isinstance(name, str) and name.strip():
                names.add(name.strip().upper())
    return sorted(names)


def register(console: ConsoleUi) -> None:
    @ui.page("/kline", title=f"K 线 · {TITLE}")
    def kline_page():
        shell = enter(console, page="kline", parts=PARTS)
        if isinstance(shell, RedirectResponse):
            return shell
        build(shell)
        shell.start()


def _kv(label: str, value: str, *, tone: str | None = None, kernel: bool = False, marker: str | None = None) -> None:
    """摘要栏里的一行「名称 值」（值等宽、右对齐）。``kernel``：值里带内核原文（标 lang=zh-CN）。"""
    with ui.element("div").classes("dmr-kline-kv"):
        ui.label(label).classes("dmr-kline-kv__label")
        value_label = ui.label(value).classes("dmr-kline-kv__value dmr-num" + (f" dmr-val--{tone}" if tone else ""))
        if kernel:
            value_label.classes("dmr-kernel-text")
            value_label.props["lang"] = "zh-CN"
        if marker:
            value_label.mark(marker)


def build(shell: Shell) -> None:
    controller = shell.controller
    tz = shell.console.tz
    config = shell.console.config
    # 已画出的 K 线：数据版本、对应的合约与周期、那次成功拉取的时刻（换了合约而内核回的数据恰好相同——比如两个都没有 K 线——
    # 时版本号不变，靠后两项把标题与本合约持仓换过来）
    # latest、tf：图上最新一根的开盘时间与这份数据的周期（陈旧提示每个刷新周期只拿这两个数与时钟比，不重新解析 K 线）；
    # settled：进页面后的第一次拉取有了结果（成功或失败）。在那之前图上可能是本会话上次留下的数据，不对着它提示陈旧
    # gap：已显示的「为什么不足要的根数」是哪一种（None = 没显示）
    rendered: dict = {"candles": -1, "query": None, "fetched": None, "side": None, "quick": None, "latest": None, "tf": None,
                      "stale": "", "settled": False, "gap": None}
    if EV.is_engine(controller.state, controller.env_hint):
        # 引擎模式（§6.4 /kline）：周期只有设置里的短周期、长周期；记住的周期不是其中之一时进页取短周期
        remembered = controller.kline_query()
        engine_frames = dict(EV.kline_timeframes(controller.state))
    else:
        remembered = controller.candles_query
        engine_frames = None
    quick_buttons: list[ui.button] = []

    header = shell.page_header(tr("K 线"), tr(SUBTITLE), parts=(*PARTS, "candles"), icon="o_candlestick_chart")
    header.title.mark("page-header-title", "kline-title")  # 既有标记 kline-title 随标题进了页头（文字「K 线」不变）

    async def load() -> None:
        text = symbol.value.strip().upper() if isinstance(symbol.value, str) else ""
        input_error.set_text("" if text else tr("请输入合约代码，例如 BTCUSDT"))
        if not text:
            return
        await controller.refresh_candles({**remembered, "symbol": text, "tf": timeframe.value})
        if "candles" not in controller.errors:  # 拉到了：即使与上次的数据相同（比如两个合约都没有 K 线）也按新合约重画
            rendered["candles"] = -1
        await shell._tick()  # noqa: SLF001 - 同一个外壳，拉完立刻重画

    async def first_load() -> None:
        if EV.is_engine(controller.state, controller.env_hint):
            await controller.refresh_candles(dict(remembered))  # 引擎模式：进页的周期可能换成了短周期
        else:
            await controller.refresh_candles()
        rendered["settled"] = True

    async def refresh() -> None:
        await controller.refresh(PARTS)
        await controller.refresh_candles()
        await shell._tick()  # noqa: SLF001

    async def poll() -> None:
        await controller.refresh_candles_if_due(max_age_s=config.poll_interval_s * 0.8)

    async def pick(name: str) -> None:
        symbol.set_value(name)
        await load()

    with header.actions:
        shell.utility_button(tr("刷新"), refresh, "btn-refresh").props("icon=o_refresh")
    with shell.body:
        with ui.element("div").classes("dmr-kline-toolbar").mark("kline-toolbar"):
            with ui.element("div").classes("dmr-kline-toolbar__fields"):
                symbol = ui.input(tr("合约"), value=str(remembered.get("symbol", "BTCUSDT"))).props("dense").classes(
                    "dmr-w-symbol").mark("kline-symbol")
                if EV.is_engine(controller.state, controller.env_hint):
                    # 两个周期按钮：设置里的短周期、长周期（标题带「短周期」「长周期」）；设置还没写给引擎时只有记住的那个
                    choices = engine_frames or {remembered.get("tf"): str(remembered.get("tf"))}
                    timeframe = ui.select(choices, value=remembered.get("tf") if remembered.get("tf") in choices else next(iter(choices)),
                                          label=tr("周期")).props("dense").classes("dmr-kline-tf").mark("kline-tf")
                else:
                    timeframe = ui.select({key: tr(text) for key, text in TIMEFRAMES.items()},
                                          value=remembered.get("tf") if remembered.get("tf") in TIMEFRAMES else "15m",
                                          label=tr("周期")).props("dense").classes("dmr-kline-tf").mark("kline-tf")
                shell.utility_button(tr("查看"), load, "btn-kline-load").props(remove="flat dense").props(
                    "outline color=dmr-action-text")  # 次要
            with ui.element("div").classes("dmr-kline-quick").mark("kline-quick") as quick:
                ui.label(tr(QUICK_LABEL)).classes("dmr-kline-quick__label")
                quick_box = kit.kernel_text(ui.element("div").classes("dmr-kline-quick__list dmr-kernel-text"))  # 合约代码是内核数据
            quick.props["role"] = "group"
            quick.props["aria-label"] = tr(QUICK_LABEL)
        input_error = ui.label("").classes("dmr-reason dmr-field-error").mark("kline-input-error")
        error = kit.kernel_text(ui.label("").classes("dmr-part-errors dmr-kernel-text").mark("kline-error"))
        stale = ui.label("").classes("dmr-reason dmr-reason-warn").mark("kline-stale")  # 警示样式与设置页的提示相同
        stale.props["role"] = "status"
        stale.set_visibility(False)
        gap = ui.label("").classes("dmr-reason").mark("kline-gap")  # 平常的说明；没补到时加上警示样式
        gap.set_visibility(False)
        no_dmr: ui.label | None = None
        if EV.is_engine(controller.state, controller.env_hint):  # 引擎模式：DMR 全是空时副图处写明（值是引擎每轮记下的原值）
            no_dmr = ui.label(tr(EV.KLINE_NO_DMR)).classes("dmr-eng-note").mark("kline-no-dmr")
            no_dmr.set_visibility(False)
        with ui.element("div").classes("dmr-kline-layout"):
            with kit.panel(" ", icon="o_candlestick_chart", marker="kline-chart-panel", flush=True) as chart_panel:
                holder = ui.column().classes("w-full gap-1 dmr-kline-holder")
            chart_panel.root.classes("dmr-kline-chart-panel")
            kit.kernel_text(chart_panel.title)  # 标题里是合约代码（内核数据）与周期
            with ui.element("div").classes("dmr-kline-side").mark("kline-side"):
                with kit.panel(tr("行情摘要"), icon="o_query_stats", marker="kline-market"):
                    with kit.kpi_grid(marker="kline-kpis"):
                        t_close = kit.kpi_tile(tr("最新收盘"), marker="kline-kpi-close")
                        t_change = kit.kpi_tile(tr("区间涨跌幅"), marker="kline-kpi-change")
                        t_high = kit.kpi_tile(tr("区间最高"), marker="kline-kpi-high")
                        t_low = kit.kpi_tile(tr("区间最低"), marker="kline-kpi-low")
                    market_note = ui.label("").classes("dmr-kline-note").mark("kline-market-note")
                with kit.panel(tr("当前持仓"), icon="o_account_balance_wallet", marker="kline-positions") as positions:
                    positions_box = ui.element("div").classes("dmr-kline-list")
                    ui.label(tr("距止损 = 标记价到止损价的距离占标记价的比例；颜色只是提示，不是风控规则。")).classes(
                        "dmr-kline-note")
                with positions.actions:
                    ui.link(tr("前往持仓页"), "/positions").classes("dmr-more-link").mark("kline-positions-link")
                kit.kernel_text(positions.subtitle)
                with kit.panel(tr("近期成交"), icon="o_receipt_long", marker="kline-trades") as trades:
                    trades_box = ui.element("div").classes("dmr-kline-list")
                with kit.panel(tr("止损摘要"), icon="o_shield", marker="kline-stops"):
                    summary = ui.label("").classes("dmr-hint").mark("kline-summary")
                    stops_box = ui.element("div").classes("dmr-kline-list")
                    ui.label(tr("图中虚线是止损线；未平仓持仓的当前止损画到最新一根 K 线。")).classes("dmr-kline-note")

    def shown_query() -> dict:
        """图上这份数据的合约与周期：已入库的数据是哪个合约、哪个周期的就是哪个；还没有任何数据时是页面要的那一对。"""
        if controller.candles_symbol is not None:
            return {"symbol": controller.candles_symbol, "tf": controller.candles_tf}
        return controller.candles_query

    def current_symbol() -> str:
        name = shown_query().get("symbol")
        return name.strip().upper() if isinstance(name, str) else ""

    def current_tf() -> str:
        code = shown_query().get("tf")
        if EV.is_engine(controller.state, controller.env_hint):
            return dict(EV.kline_timeframes(controller.state)).get(code) or str(code or "")
        return tr(TIMEFRAMES[code]) if code in TIMEFRAMES else str(code or "")

    def query_key() -> tuple[str, object]:
        return current_symbol(), shown_query().get("tf")

    def draw() -> None:
        rendered.update(candles=controller.versions["candles"], query=query_key(), fetched=controller.fetched_ms.get("candles"))
        holder.clear()
        loaded = controller.loaded("candles")
        data = controller.candles
        rendered.update(latest=K.last_open(data) if loaded else None, tf=controller.candles_tf)
        option = styled_option(T.kline_option(S.chart_data(data), tz=tz, palette=kline_palette(shell.updown, shell.theme)),
                               dark=shell.theme is True)
        name, tf = current_symbol(), current_tf()
        chart_panel.set_title(f"{name} · {tf}" if name else tf)
        with holder:
            if loaded and option["xAxis"][0]["data"]:
                theme, classes = chart_look(shell.theme)
                chart = ui.echart(option, theme=theme).classes(classes).mark("kline-chart")  # 底板与高度由类承担
                chart.props["role"] = "img"
                chart.props["aria-label"] = tr("K 线图：{symbol} {tf}").format(symbol=name, tf=tf)
            else:
                with ui.element("div").classes("dmr-kline-empty"):
                    ui.icon("o_candlestick_chart" if loaded else "o_hourglass_empty").classes("dmr-kline-empty__icon")
                    label = ui.label(tr(EMPTY_TEXT) if loaded else tr("加载中…")).classes("dmr-empty").mark("kline-empty")
                    if not loaded:
                        label.classes("dmr-loading")
        summary.set_text(T.kline_summary(data) if loaded else "")
        draw_market(loaded)
        draw_trades(loaded)
        draw_stops(loaded)

    def draw_market(loaded: bool) -> None:
        view = S.market_summary(data_if(loaded), tz=tz)
        t_close.set_value(view.last_close, sub=view.last_time if view.loaded else "")
        t_change.set_value(view.change, value_tone=view.change_tone,
                           sub=tr("首根开盘 {price}").format(price=view.first_open) if view.loaded else "")
        t_high.set_value(view.high)
        t_low.set_value(view.low)
        if view.loaded:
            chart_panel.set_subtitle(trn("{count} 根已收盘 K 线 · {first} – {last}", view.count).format(
                count=view.count, first=view.first_time, last=view.last_time))
            market_note.set_text(trn("按已取的 {count} 根已收盘 K 线计算；区间涨跌幅 = (末根收盘 − 首根开盘) ÷ 首根开盘。",
                                     view.count).format(count=view.count))
        else:
            chart_panel.set_subtitle(None)
            market_note.set_text(tr("还没有 K 线数据") if loaded else tr("加载中…"))

    def data_if(loaded: bool) -> object:
        return controller.candles if loaded else None

    def draw_trades(loaded: bool) -> None:
        trades_box.clear()
        rows, total = S.recent_trades(data_if(loaded), tz=tz, limit=TRADE_ROWS)
        trades.set_subtitle(trn("这段 K 线里 {n} 笔", total).format(n=total) if loaded else None)
        with trades_box:
            if not loaded:
                kit.skeleton(lines=2, marker="kline-trades-loading")
            elif not rows:
                kit.empty_state(tr("没有已平仓的成交"), description=tr("这段 K 线里没有已平仓的交易。"), icon="o_receipt_long",
                                compact=True, marker="kline-trades-empty")
            for index, row in enumerate(rows):
                with ui.element("div").classes("dmr-kline-item").mark(f"kline-trade-{index}"):
                    with ui.element("div").classes("dmr-kline-item__head"):
                        kit.badge(row["side"], tone="neutral")
                        ui.label(f"#{row['id']}" if row["id"] is not None else "").classes("dmr-kline-item__id dmr-num")
                        ui.label(row["exit_reason"]).classes("dmr-kline-item__meta")
                    _kv(tr("开仓价"), row["open_price"], marker=f"kline-trade-open-{index}")
                    _kv(tr("平仓价"), row["close_price"], marker=f"kline-trade-close-{index}")
                    _kv(tr("平仓时间"), row["closed"])

    def draw_stops(loaded: bool) -> None:
        stops_box.clear()
        current = S.current_stops(data_if(loaded), tz=tz)
        with stops_box:
            if not loaded:
                kit.skeleton(lines=2, marker="kline-stops-loading")
            elif not current:
                ui.label(tr("没有未平仓持仓的当前止损。")).classes("dmr-kline-note").mark("kline-stops-none")
            for index, stop in enumerate(current):
                with ui.element("div").classes("dmr-kline-item").mark(f"kline-stop-{index}"):
                    with ui.element("div").classes("dmr-kline-item__head"):
                        kit.badge(tr("当前止损"), tone="danger", icon="o_shield")
                        ui.label(f"#{stop['id']}" if stop["id"] is not None else "").classes("dmr-kline-item__id dmr-num")
                    _kv(tr("止损价"), stop["price"], marker=f"kline-stop-price-{index}")
                    _kv(tr("设定时间"), stop["since"])

    def draw_positions() -> None:
        positions_box.clear()
        name = rendered["query"][0] if rendered["query"] else current_symbol()  # 与图上画的合约一致
        positions.set_subtitle(name or None)
        with positions_box:
            if not (controller.loaded("positions") and controller.loaded("external")):
                problems = [controller.errors[p] for p in ("positions", "external") if p in controller.errors]
                if problems:  # 内核回了错误：原因原样显示（分区错误行里也有）
                    kit.kernel_text(ui.label(tr("；").join(problems)).classes("dmr-reason dmr-kernel-text").mark("kline-positions-error"))
                else:
                    kit.skeleton(lines=2, marker="kline-positions-loading")
                return
            rows = S.symbol_positions(controller.positions, controller.external, name)
            if not rows:
                kit.empty_state(tr("没有持仓"), description=tr("这个合约目前没有未平仓的持仓。"), icon="o_inbox", compact=True,
                                marker="kline-positions-empty")
            for index, row in enumerate(rows):
                danger = " dmr-kline-item--danger" if row["danger"] else ""
                with ui.element("div").classes("dmr-kline-item" + danger).mark(f"kline-pos-{index}"):
                    with ui.element("div").classes("dmr-kline-item__head"):
                        kit.badge(row["side"], tone="neutral")
                        ui.label(f"{row['status']} · {row['ownership']}").classes("dmr-kline-item__meta")
                        ui.label(row["pnl"]).classes(f"dmr-kline-item__pnl dmr-num dmr-val--{row['pnl_tone']}").mark(
                            f"kline-pos-pnl-{index}")
                    _kv(tr("数量"), row["qty"])
                    _kv(tr("开仓均价"), row["avg_price"])
                    _kv(tr("标记价"), row["mark_price"])
                    _kv(tr("止损"), row["stop"], kernel=row["stop_note"])
                    _kv(tr("距止损"), row["stop_distance"], tone=row["stop_tone"] if row["stop_tone"] in ("warn", "danger") else None,
                        marker=f"kline-pos-distance-{index}")
                    _kv(tr("保护"), row["protection"])

    def draw_quick(names: list[str]) -> None:
        """有持仓的合约一点即切（等于填好合约再点「查看」）；按钮同样遵守失联禁用。"""
        shell.forget_buttons(quick_buttons)
        quick_buttons.clear()
        quick_box.clear()
        quick.set_visibility(bool(names))
        with quick_box:
            for name in names:
                quick_buttons.append(shell.utility_button(name, lambda n=name: pick(n), f"kline-quick-{name}").classes(
                    "dmr-kline-quick__btn"))

    def update_stale() -> None:
        """所示最新一根已经落后（内核补不了）就如实说出来；不落后时隐藏。"""
        if EV.is_engine(controller.state, controller.env_hint):  # 引擎模式的周期（30m、2h……）按引擎的周期表判断（C1-R5）
            late = rendered["settled"] and K.behind(rendered["latest"], rendered["tf"], shell.console.clock.now_ms(),
                                                    periods=EV.ENGINE_PERIOD_MS)
        else:
            late = rendered["settled"] and K.behind(rendered["latest"], rendered["tf"], shell.console.clock.now_ms())
        text = tr(STALE_TEXT).format(time=fmt_minute(rendered["latest"], tz)) if late else ""
        if rendered["stale"] != text:
            rendered["stale"] = text
            stale.set_text(text)
            stale.set_visibility(bool(text))

    def update_gap() -> None:
        """所示这一段不足要的根数、更早的没有画出（或没补到）时说明原因；跟着已入库的数据走。"""
        kind = controller.candles_gap if controller.loaded("candles") and controller.candles_gap in GAP_TEXTS else None
        if rendered["gap"] != kind:
            rendered["gap"] = kind
            gap.set_text(tr(GAP_TEXTS[kind]) if kind else "")
            if kind == K.GAP_RETRY:
                gap.classes(add="dmr-reason-warn")
            else:
                gap.classes(remove="dmr-reason-warn")
            gap.set_visibility(kind is not None)

    def update() -> None:
        error.set_text(tr("K 线：{error}").format(error=controller.errors["candles"]) if "candles" in controller.errors else "")
        fetched = controller.fetched_ms.get("candles")
        switched = (rendered["query"] != query_key() and fetched != rendered["fetched"] and "candles" not in controller.errors)
        if rendered["candles"] != controller.versions["candles"] or switched:
            draw()
        update_stale()
        update_gap()
        if no_dmr is not None:
            no_dmr.set_visibility(controller.loaded("candles") and bool(controller.candles) and EV.dmr_all_null(controller.candles))
        side = (controller.versions["positions"], controller.versions["external"], rendered["query"])
        if rendered["side"] != side:
            rendered["side"] = side
            draw_positions()
        names = held_symbols(controller.positions, controller.external)
        if rendered["quick"] != names:
            rendered["quick"] = names
            draw_quick(names)

    shell.add_poller(poll)
    shell.add_updater(update)
    shell.on_theme_change(draw)  # P-10：主题只在图表初始化时生效，切换后整张重建
    shell.on_updown_change(draw)  # v3：蜡烛涨跌色跟随习惯，切换后整张重建
    draw()
    draw_positions()
    rendered["quick"] = held_symbols(controller.positions, controller.external)
    draw_quick(rendered["quick"])
    ui.timer(0.01, first_load, once=True)

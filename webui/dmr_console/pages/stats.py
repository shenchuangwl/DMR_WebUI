"""统计页：顶部三个大数字依次为盈亏比、盈利率、胜率（顺序固定），下面是其它指标；按模型、归属、方向、合约分组的表；混合仓单列。
统计都在内核算（净盈亏已扣手续费和资金费），页面只格式化。

v3「收益分析」版面（自上而下）：页头（标题、副标题、新鲜度、刷新）→ 统计区间工具条（开始、结束日期，查询，当前区间）→ 三个大数字
→ 绩效明细（内核给的八项）→ 派生指标（控制台按逐笔算：最大回撤、最长连续亏损、平均每笔净盈亏、盈利笔均值、亏损笔均值）→ 图表
（累计净盈亏与回撤、每日净盈亏、按合约净盈亏、单笔净盈亏分布）→ 四张分组表 → 混合仓 → 口径说明。既有元素的文字、标记与类名都保留。

派生指标与图表的数据来自 ``GET /trades``（控制器的 ``stats_trades``：与统计查询同一时间范围，按平仓时间新的在前，最多取内核单次
上限的笔数；取不全时写明「仅含最近 N 笔」），计算都在 ``analytics``（Decimal）。图表颜色取 CSS 令牌（跟随明暗主题与涨跌色习惯），
主题或习惯切换后整张重建。图表有可访问名称（role=img + aria-label），空数据时显示空态。
"""
from __future__ import annotations

from fastapi.responses import RedirectResponse
from nicegui import ui
from nicegui.elements.mixins.text_element import TextElement

from dmr_console import analytics as A
from dmr_console import engineviews as EV
from dmr_console import tradeviews as T
from dmr_console.app import TITLE, ConsoleUi
from dmr_console.components import kit
from dmr_console.components.gridslot import GridSlot
from dmr_console.components.grids import stats_group_grid_options
from dmr_console.i18n import N_, tr
from dmr_console.pages.shell import NAV_ICONS, Shell, enter, utc_offset_label

PARTS = ("state",)
FRESH_PARTS = ("state", "stats")  # 页头「更新于」看这几部分里最旧的一次成功拉取（逐笔不在其中：只在统计变了时重拉，见 poll）
# 收益分析的逐笔（最多 1000 笔）不随每个拉取周期重拉：统计变了（有交易平仓或资金费补记）就立刻重拉，统计没变时最多隔这么久兜底一次；
# 上次没取到时按正常节奏重试。减轻内核负担，图表与统计仍在同一个周期里一致
ANALYSIS_BACKSTOP_S = 60.0
DETAIL_KEYS = tuple(key for key, _ in T.DETAIL_LABELS)
# 分组表首列的列头（源文，建表时按当前语言翻译）。v2 由标题「按模型」截掉「按」得到；改为按分组键取，不依赖显示文字（W1-A §4.3）
GROUP_HEADERS = {"model": N_("模型"), "ownership": N_("归属"), "side": N_("方向"), "symbol": N_("合约")}
SUBTITLE = N_("收益分析：已平仓交易的关键指标、累计净盈亏曲线与分组表现")
KERNEL_NOTE = N_("净盈亏已扣除手续费和资金费；盈亏比 = 盈利交易平均净盈亏 ÷ |亏损交易平均净盈亏|；盈利率 = 净盈亏合计 ÷ 开仓名义金额合计。")
MIXED_TITLE = N_("混合仓（单列，不并入上面的任何分组）")
EMPTY_GROUP = N_("（无）")
DETAIL_SIGNED = frozenset({"net_pnl", "gross_pnl", "max_win", "max_loss"})  # 明细里按正负着色的项（按显示值）
# 派生指标块：(键, 标签源文, 图标)
DERIVED = (("max_drawdown", N_("最大回撤（USDT）"), "o_trending_down"), ("streak", N_("最长连续亏损"), "o_format_list_numbered"),
           ("avg_net", N_("平均每笔净盈亏（USDT）"), "o_functions"), ("avg_win", N_("盈利笔均值（USDT）"), "o_north_east"),
           ("avg_loss", N_("亏损笔均值（USDT）"), "o_south_east"))
# 图表：(键, 标题源文, 副标题源文, 图标)。宽屏排法（styles/stats.py）：累计整行 → 每日与分布并排 → 按合约整行（高度随合约数）；
# DOM 顺序与视觉顺序一致
CHARTS = (("equity", N_("累计净盈亏与回撤"), N_("按平仓时间逐笔累计（USDT）；阴影为最大回撤区间"), "o_show_chart"),
          ("daily", N_("每日净盈亏"), N_("按本机时区的平仓日期汇总（USDT）"), "o_calendar_month"),
          ("histogram", N_("单笔净盈亏分布"), N_("按净盈亏区间统计笔数（USDT）"), "o_equalizer"),
          ("symbol", N_("按合约净盈亏"), N_("不含混合仓，与按合约分组表同口径（USDT）"), "o_align_horizontal_left"))
BUILDERS = {"equity": A.equity_option, "daily": A.daily_option, "symbol": A.symbol_option, "histogram": A.histogram_option}
ARIA = {"equity": A.equity_aria, "daily": A.daily_aria, "symbol": A.symbol_aria, "histogram": A.histogram_aria}
NO_TRADES = N_("所选区间内没有已平仓的交易")
NO_TRADES_HINT = N_("换一个统计区间再查询；交易平仓后会出现在这里。")
NO_DATA_YET = N_("暂时取不到逐笔数据")
NO_DATA_HINT = N_("内核给的原因见上方的错误行；恢复后会自动重画。")
# 第二阶段（C-6，§10 R-20 ②）：引擎模式另加「引擎分组」面板（下拉只请求选中的那一种）与「资金与执行」面板（engine_extra 有时才显示）
ENGINE_GROUP_TITLE = N_("引擎分组")
ENGINE_GROUP_BY = N_("分组方式")
ENGINE_GROUP_LABELS = {"program": N_("程序"), "timeframe": N_("周期"), "exit_reason": N_("平仓原因"), "day": N_("按日"),
                       "week": N_("按周"), "month": N_("按月")}
ENGINE_EQUITY_TITLE = N_("权益曲线（最近 7 天）")
ENGINE_EQUITY_EMPTY = N_("最近 7 天没有账户快照")


def register(console: ConsoleUi) -> None:
    @ui.page("/stats", title=f"统计 · {TITLE}")
    def stats_page():
        shell = enter(console, page="stats", parts=PARTS)
        if isinstance(shell, RedirectResponse):
            return shell
        build(shell)
        shell.start()


def _detail_block(prefix: str) -> dict[str, ui.label]:
    values: dict[str, ui.label] = {}
    with ui.element("div").classes("dmr-detail-grid dmr-stats-details"):
        for key, label in T.DETAIL_LABELS:
            with ui.column().classes("dmr-detail dmr-stats-detail"):
                ui.label(tr(label)).classes("dmr-hint dmr-stats-detail__label")
                values[key] = ui.label(tr("加载中…")).classes("dmr-detail-value dmr-num").mark(f"{prefix}-{key}")
    return values


def _set_signed(label: ui.label, text: str, *, signed: bool) -> None:
    """写文字；signed 时按显示值的正负加涨跌色（显示为 0.00 时不着色，P-18c）。"""
    label.set_text(text)
    sign = A.shown_sign(text) if signed else 0
    label.classes(remove="dmr-val--up dmr-val--down")
    if sign:
        label.classes(add=f"dmr-val--{'up' if sign > 0 else 'down'}")


def range_text(since: str, until: str) -> str:
    """工具条右侧的「当前区间」：按已提交查询的输入框文字写（日期本身两种语言写法相同）。"""
    since, until = since.strip(), until.strip()
    if since and until:
        return tr("当前区间：{since} 至 {until}").format(since=since, until=until)
    if since:
        return tr("当前区间：{since} 起").format(since=since)
    if until:
        return tr("当前区间：截至 {until}").format(until=until)
    return tr("当前区间：全部")


def build(shell: Shell) -> None:
    controller = shell.controller
    config = shell.console.config
    tz = shell.console.tz
    rendered: dict[str, object] = {"stats": -1, "stats_trades": -1, "stats_trades_failed": False}
    group_slots: dict[str, GridSlot] = {}
    holders: dict[str, ui.element] = {}
    coverage_pills: list[kit.Badge] = []

    async def query() -> None:
        params, problem = T.trade_query(symbol="", ownership=None, model=None, side=None, since=since.value, until=until.value,
                                        tz=tz)
        filter_error.set_text(problem)
        if problem:
            return
        window = {k: v for k, v in params.items() if k in ("since_ms", "until_ms")}
        range_label.set_text(range_text(since.value or "", until.value or ""))
        await controller.refresh_stats(window)
        await controller.refresh_stats_trades(window)  # 收益分析与统计用同一时间范围
        await shell._tick()  # noqa: SLF001 - 同一个外壳，拉完立刻重画

    async def refresh() -> None:
        await controller.refresh(PARTS)
        await controller.refresh_stats()
        await controller.refresh_stats_trades()
        if EV.is_engine(controller.state, controller.env_hint):
            await controller.refresh_account_history()  # 第二阶段 C-6：权益曲线
        await shell._tick()  # noqa: SLF001

    async def poll() -> None:
        seen = controller.versions["stats"]
        await controller.refresh_stats_if_due(max_age_s=config.poll_interval_s * 0.8)
        if controller.versions["stats"] != seen:
            await controller.refresh_stats_trades()
            return
        retry = "stats_trades" in controller.errors or not controller.loaded("stats_trades")
        await controller.refresh_stats_trades_if_due(max_age_s=config.poll_interval_s * 0.8 if retry else ANALYSIS_BACKSTOP_S)
        if EV.is_engine(controller.state, controller.env_hint):  # 第二阶段 C-6：权益曲线只在统计页在线时拉，兜底节奏同收益分析
            await controller.refresh_account_history_if_due(max_age_s=ANALYSIS_BACKSTOP_S)

    async def pick_engine_group(group: object) -> None:
        if group in EV.ENGINE_STATS_GROUPS and group != controller.engine_stats_group:
            await controller.refresh_stats(engine_group=str(group))  # 只多要选中的那一种（R-20 ②）
            await shell._tick()  # noqa: SLF001

    def build_engine_panels() -> dict[str, object]:
        """引擎模式（第二阶段 C-6）的两块：引擎分组（下拉 + 一张分组表）、资金与执行（engine_extra 的数字、执行偏差表、
        权益曲线）。返回页面更新时要用到的元素。"""
        parts: dict[str, object] = {}
        with kit.panel(tr(ENGINE_GROUP_TITLE), flush=True, marker="stats-engine-group") as group_panel:
            group_panel.root.classes("dmr-stats-group")
            group_panel.title.classes("dmr-h2")
            with group_panel.actions:
                ui.select({key: tr(ENGINE_GROUP_LABELS[key]) for key in EV.ENGINE_STATS_GROUPS}, value=controller.engine_stats_group,
                          label=tr(ENGINE_GROUP_BY), on_change=lambda e: pick_engine_group(e.value)).props("dense").classes(
                    "dmr-w-select").mark("stats-engine-group-select")
            parts["group_slot"] = GridSlot(
                "stats-grid-engine", "stats-empty-engine",
                lambda rows: stats_group_grid_options(tr(ENGINE_GROUP_LABELS.get(EV.engine_group_rows(controller.stats)[0] or "",
                                                                                 ENGINE_GROUP_TITLE)), rows),
                empty_text=EMPTY_GROUP)
        with kit.panel(tr(EV.STATS_EXTRA_TITLE), icon="o_account_balance", marker="stats-engine-extra") as extra_panel:
            extra_panel.root.classes("dmr-stats-details-panel")
            with ui.element("div").classes("dmr-detail-grid dmr-stats-details"):
                values = {}
                for key, label, _text in EV.engine_extra_rows(None):
                    with ui.column().classes("dmr-detail dmr-stats-detail"):
                        ui.label(label).classes("dmr-hint dmr-stats-detail__label")
                        values[key] = ui.label("").classes("dmr-detail-value dmr-num").mark(f"stats-engine-extra-{key}")
            parts["extra_values"] = values
            ui.label(tr(EV.STATS_NET_RETURN_NOTE)).classes("dmr-hint").mark("stats-engine-net-return-note")
            exec_table = ui.table(columns=EV.table_columns(EV.EXECUTION_COLUMNS), rows=[], row_key="key").props(
                "dense flat bordered wrap-cells separator=cell").classes("w-full dmr-ledger").mark("stats-engine-execution")
            exec_table.props["no-data-label"] = tr(EMPTY_GROUP)
            parts["exec_table"] = exec_table
            exec_note = ui.label(tr(EV.STATS_EXEC_DRY_NOTE)).classes("dmr-hint").mark("stats-engine-exec-dry-note")
            exec_note.set_visibility(False)
            parts["exec_note"] = exec_note
            ui.label(tr(ENGINE_EQUITY_TITLE)).classes("dmr-hint").mark("stats-engine-equity-title")
            parts["history_error"] = kit.kernel_text(ui.label("").classes("dmr-part-errors dmr-kernel-text").mark(
                "stats-engine-equity-error"))
            parts["equity_holder"] = ui.element("div").classes("dmr-stats-chart-slot")
        extra_panel.root.set_visibility(False)
        parts["extra_panel"] = extra_panel.root
        return parts

    header = shell.page_header(tr("统计"), tr(SUBTITLE), parts=FRESH_PARTS, icon=NAV_ICONS["stats"])
    header.title.classes("dmr-h2 dmr-page-title").mark("page-header-title", "stats-title")  # 既有标记与类名留在 h1 上
    with header.actions:
        shell.utility_button(tr("刷新"), refresh, "btn-refresh").props(remove="flat dense").props(
            "outline icon=refresh color=dmr-action-text").classes("dmr-head-btn")

    with shell.body:
        with kit.panel(marker="stats-toolbar") as toolbar:
            toolbar.root.classes("dmr-toolbar dmr-stats-toolbar")
            with ui.row().classes("items-end gap-2 dmr-toolbar__row"):
                since = ui.input(tr("开始日期（年-月-日）")).props("dense clearable").classes("dmr-w-date").mark("flt-since")
                until = ui.input(tr("结束日期（年-月-日）")).props("dense clearable").classes("dmr-w-date").mark("flt-until")
                shell.utility_button(tr("查询"), query, "btn-stats-query").props(remove="flat dense").props(
                    "outline color=dmr-action-text")  # 次要
                range_label = ui.label(range_text("", "")).classes("dmr-toolbar__note").mark("stats-range")
            filter_error = ui.label("").classes("dmr-reason dmr-field-error").mark("stats-filter-error")
        error = kit.kernel_text(ui.label("").classes("dmr-part-errors dmr-kernel-text").mark("stats-error"))

        big_values: list[ui.label] = []
        big_notes: list[ui.label] = []
        with ui.element("div").classes("dmr-big-row dmr-stats-headline").mark("stats-headline"):
            for number, key in enumerate(T.HEADLINE_KEYS, start=1):  # 顺序：盈亏比、盈利率、胜率
                with ui.column().classes("dmr-big dmr-stats-big"):
                    ui.label(tr(T.HEADLINE_LABELS[key])).classes("dmr-big-label").mark(f"stat-big-label-{number}")
                    big_values.append(ui.label(tr("加载中…")).classes("dmr-big-value").mark(f"stat-big-{number}"))
                    big_notes.append(ui.label("").classes("dmr-hint").mark(f"stat-big-note-{number}"))

        with kit.panel(tr("绩效明细"), subtitle=tr("内核按所选区间的全部已平仓交易计算"), icon="o_table_rows",
                       marker="stats-details-panel") as details_panel:
            details_panel.root.classes("dmr-stats-details-panel")
            details = _detail_block("stat-detail")

        with kit.panel(tr("派生指标"), subtitle=tr("控制台按逐笔数据计算"), icon="o_functions", marker="stats-derived") as derived:
            derived.root.classes("dmr-stats-derived")
            with derived.actions:
                sample_pill = kit.pill(tr(A.SAMPLE_NOTE), tone="warn", icon="o_info", marker="stats-sample-note")
                coverage_pills.append(kit.pill("", tone="info", icon="o_filter_alt", marker="stats-coverage"))
            with kit.kpi_grid(marker="stats-derived-grid").classes("dmr-stats-derived-grid"):
                tiles = {key: kit.kpi_tile(tr(label), icon=icon, marker=f"stat-derived-{key}") for key, label, icon in DERIVED}
        sample_pill.root.set_visibility(False)
        coverage_pills[0].root.set_visibility(False)

        analysis_error = kit.kernel_text(ui.label("").classes("dmr-part-errors dmr-kernel-text").mark("stats-analysis-error"))
        with ui.element("div").classes("dmr-stats-charts").mark("stats-charts"):
            for key, title, subtitle, icon in CHARTS:
                with kit.panel(tr(title), subtitle=tr(subtitle), icon=icon, marker=f"stats-chart-{key}-panel") as chart_panel:
                    chart_panel.root.classes(f"dmr-stats-chart-panel dmr-stats-chart-panel--{key}")
                    if key == "equity":
                        with chart_panel.actions:
                            pill = kit.pill("", tone="info", icon="o_filter_alt", marker="stats-coverage-chart")
                        pill.root.set_visibility(False)
                        coverage_pills.append(pill)
                    holders[key] = ui.element("div").classes("dmr-stats-chart-slot")

        for group_by in T.GROUP_BY_KEYS:
            with kit.panel(tr(T.GROUP_TITLES[group_by]), flush=True, marker=f"stats-group-{group_by}") as group_panel:
                group_panel.root.classes("dmr-stats-group")
                group_panel.title.classes("dmr-h2").mark(f"stats-group-{group_by}-title", f"stats-group-title-{group_by}")
                group_slots[group_by] = GridSlot(f"stats-grid-{group_by}", f"stats-empty-{group_by}",
                                                 lambda rows, header=GROUP_HEADERS[group_by]: stats_group_grid_options(header, rows),
                                                 empty_text=EMPTY_GROUP)

        engine_parts = build_engine_panels() if EV.is_engine(controller.state, controller.env_hint) else None

        with kit.panel(tr(MIXED_TITLE), icon="o_merge_type", marker="stats-mixed") as mixed_panel:
            mixed_panel.root.classes("dmr-stats-mixed")
            mixed_panel.title.classes("dmr-h2").mark("stats-mixed-panel-title", "stats-mixed-title")
            mixed_headline = ui.label("").classes("dmr-hint").mark("stat-mixed-headline")
            mixed = _detail_block("stat-mixed")

        with kit.panel(tr("口径说明"), icon="o_rule", marker="stats-method") as method_panel:
            method_panel.root.classes("dmr-stats-method")
            with ui.element("ul").classes("dmr-method-list"):
                kernel_note = TextElement(tag="li", text=tr(KERNEL_NOTE)).classes("dmr-hint").mark("stats-kernel-note")
                unrealized_note = None
                if EV.is_engine(controller.state, controller.env_hint):  # 第二阶段 C-6 第 1 条：真实模式多一条
                    unrealized_note = TextElement(tag="li", text=tr(EV.STATS_UNREALIZED_NOTE)).classes("dmr-hint").mark(
                        "stats-engine-unrealized-note")
                    unrealized_note.set_visibility(False)
                # 引擎模式（C-V-1）：回撤、连亏写明由内核计算，第 7 条不说「内核没有权益时间序列」；缺省模式文字不变
                notes = A.method_notes(utc_offset_label(tz, shell.console.clock.now_ms()), engine=engine_parts is not None)
                for index, note in enumerate(notes, start=1):
                    TextElement(tag="li", text=note).classes("dmr-hint").mark(f"stats-method-note-{index}")

    def draw_charts() -> None:
        loaded = controller.loaded("stats_trades")
        analysis = A.analyze(controller.stats_trades, tz=tz) if loaded else None
        failed = "stats_trades" in controller.errors
        for key, holder in holders.items():
            holder.clear()
            with holder:
                if analysis is None:
                    if failed:
                        kit.empty_state(tr(NO_DATA_YET), description=tr(NO_DATA_HINT), icon="o_cloud_off", compact=True,
                                        marker=f"stats-chart-{key}-empty")
                    else:
                        kit.skeleton(block=True, marker=f"stats-chart-{key}-loading")
                elif not analysis.points:
                    kit.empty_state(tr(NO_TRADES), description=tr(NO_TRADES_HINT), icon="o_query_stats", compact=True,
                                    marker=f"stats-chart-{key}-empty")
                else:
                    chart = ui.echart(BUILDERS[key](analysis, updown=shell.updown)).classes(
                        f"dmr-stats-chart dmr-stats-chart--{key}").mark(f"stats-chart-{key}")
                    chart.props["role"] = "img"
                    chart.props["aria-label"] = ARIA[key](analysis)
                    if key == "symbol":
                        chart.style(f"height: {A.chart_height(analysis)}px")

    def update_derived() -> None:
        trades_loaded, stats_loaded = controller.loaded("stats_trades"), controller.loaded("stats")
        data = controller.stats if isinstance(controller.stats, dict) else {}
        overall = data.get("overall") if stats_loaded else None
        analysis = A.analyze(controller.stats_trades if trades_loaded else None, tz=tz)
        texts = A.metric_texts(analysis, overall=overall)
        engine_keys: frozenset[str] = frozenset()
        if engine_parts is not None:
            # 第二阶段 C-6 第 4 条：引擎模式的最大回撤、最长连续亏损直接显示内核 engine_extra 的数值（不再按前 1000 笔重算）
            texts.update(EV.engine_derived_texts(EV.engine_extra_of(data)))
            engine_keys = frozenset({"max_drawdown", "streak"})
        for key, tile in tiles.items():
            item = texts[key]
            waiting = not stats_loaded if key == "avg_net" or key in engine_keys else not trades_loaded
            tile.set_value(item["value"], sub=tr("加载中…") if waiting else item["sub"], value_tone=item["tone"])
        sample_pill.root.set_visibility(A.small_sample(A.kernel_count(overall)))
        cover = A.coverage_text(analysis.cover) if trades_loaded else ""
        for pill in coverage_pills:
            pill.set_text(cover)
            pill.root.set_visibility(bool(cover))

    def draw_equity() -> None:
        """第二阶段 C-6：权益曲线（GET /engine/account_history）；样式沿用累计净盈亏图。"""
        holder = engine_parts["equity_holder"]
        holder.clear()
        points = A.account_points(controller.account_history)
        with holder:
            if not controller.loaded("account_history"):
                kit.skeleton(block=True, marker="stats-engine-equity-loading")
            elif not points:
                kit.empty_state(tr(ENGINE_EQUITY_EMPTY), icon="o_show_chart", compact=True, marker="stats-engine-equity-empty")
            else:
                chart = ui.echart(A.account_equity_option(points, tz=tz, updown=shell.updown)).classes(
                    "dmr-stats-chart dmr-stats-chart--equity").mark("stats-engine-equity")
                chart.props["role"] = "img"
                chart.props["aria-label"] = A.account_equity_aria(points)

    def update_engine() -> None:
        """第二阶段 C-6：口径说明第一条按模式换文字；引擎分组表；资金与执行面板（engine_extra 有时才显示）；权益曲线。"""
        data = controller.stats if isinstance(controller.stats, dict) else {}
        note = EV.stats_kernel_note(controller.state, data if controller.loaded("stats") else None)
        kernel_note.set_text(note if note is not None else tr(KERNEL_NOTE))
        if unrealized_note is not None:
            unrealized_note.set_visibility(EV.engine_mode(controller.state) == "live")
        history_error = engine_parts["history_error"]
        history_error.set_text(tr("权益曲线：{error}").format(error=controller.errors["account_history"])
                               if "account_history" in controller.errors else "")
        stats_key = (controller.versions["stats"], controller.loaded("stats"), EV.engine_mode(controller.state))
        if rendered.get("engine_stats") != stats_key:
            rendered["engine_stats"] = stats_key
            _by, rows = EV.engine_group_rows(data)
            engine_parts["group_slot"].show(rows, loaded=controller.loaded("stats"))
            extra = EV.engine_extra_of(data)
            engine_parts["extra_panel"].set_visibility(extra is not None)
            for key, _label, text in EV.engine_extra_rows(extra):
                engine_parts["extra_values"][key].set_text(text)
            table = engine_parts["exec_table"]
            table.rows = EV.keyed(EV.execution_rows(extra))
            table.update()
            engine_parts["exec_note"].set_visibility(EV.engine_mode(controller.state) == "dry")
        history_key = (controller.versions["account_history"], controller.loaded("account_history"))
        if rendered.get("engine_history") != history_key:
            rendered["engine_history"] = history_key
            draw_equity()

    def update() -> None:
        if engine_parts is not None:
            update_engine()
        error.set_text(tr("统计：{error}").format(error=controller.errors["stats"]) if "stats" in controller.errors else "")
        analysis_error.set_text(tr("收益分析：{error}").format(error=controller.errors["stats_trades"])
                                if "stats_trades" in controller.errors else "")
        stats_changed = rendered["stats"] != controller.versions["stats"]
        failed = "stats_trades" in controller.errors  # 取失败不改版本号：失败与恢复也要重画（骨架 ↔ 取不到的空态）
        trades_changed = rendered["stats_trades"] != controller.versions["stats_trades"] or rendered["stats_trades_failed"] != failed
        if trades_changed:
            rendered["stats_trades"], rendered["stats_trades_failed"] = controller.versions["stats_trades"], failed
            draw_charts()
        if stats_changed or trades_changed:
            update_derived()
        if not stats_changed:
            return
        rendered["stats"] = controller.versions["stats"]
        data = controller.stats if isinstance(controller.stats, dict) else {}
        loaded = controller.loaded("stats")
        for label, note, item in zip(big_values, big_notes, T.stats_headline(data.get("overall") if loaded else None)):
            _set_signed(label, item["value"] if loaded else tr("加载中…"), signed=loaded and item["key"] == "profit_rate")
            note.set_text(item["note"] if loaded else "")
        for target, block in ((details, data.get("overall")), (mixed, data.get("mixed"))):
            for item in T.stats_details(block):
                _set_signed(target[item["key"]], item["value"], signed=item["key"] in DETAIL_SIGNED)
        mixed_headline.set_text(" · ".join(f"{h['label']} {h['value']}" for h in T.stats_headline(data.get("mixed"))) if loaded else "")
        groups = data.get("groups") if isinstance(data.get("groups"), dict) else {}
        for group_by, slot in group_slots.items():
            slot.show(T.stats_group_rows(groups.get(group_by), group_by), loaded=loaded)

    shell.add_poller(poll)
    shell.add_updater(update)
    shell.on_theme_change(draw_charts)  # 图表颜色在初始化时从令牌读取：主题、涨跌色习惯变了就整张重建
    shell.on_updown_change(draw_charts)
    draw_charts()
    ui.timer(0.01, lambda: controller.refresh_stats({}), once=True)
    ui.timer(0.01, lambda: controller.refresh_stats_trades({}), once=True)  # 进页面从「全部时间」开始，与统计一致
    if engine_parts is not None:  # 第二阶段 C-6：权益曲线随主题重建；进页面拉一次
        shell.on_theme_change(draw_equity)
        ui.timer(0.02, controller.refresh_account_history, once=True)

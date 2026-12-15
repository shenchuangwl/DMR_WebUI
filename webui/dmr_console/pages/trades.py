"""逐笔交易页：一笔 = 仓位从零变非零到再次归零。表格（AG Grid，可排序）列出开平时间（本地时间）、合约、方向、归属、数量、开平均价、
毛盈亏、手续费、资金费、净盈亏、入场原因、出场原因；可按合约、归属、模型、方向、时间范围筛选（筛选在内核做，页面只发参数）。

v3 版面：页头（标题、副标题、新鲜度、刷新）→ 筛选工具条（既有的六个筛选与查询）→ 结果摘要条 → 表格面板。
摘要条只对「已加载」的行算净盈亏合计与胜率（``analytics.loaded_summary``，Decimal），与内核给的符合条件总笔数（``total``，既有的
「共 N 笔」文字）分开写；取不全时提示缩小范围。毛盈亏、净盈亏按各自显示值的正负着色，显示为 0.00 时用中性色（P-18b、P-18c，
见 ``components/grids.trade_grid_options``）。既有元素的文字、标记与类名都保留。
"""
from __future__ import annotations

from fastapi.responses import RedirectResponse
from nicegui import ui

from dmr_console import analytics as A
from dmr_console import engineviews as EV
from dmr_console import labels as L
from dmr_console import tradeviews as T
from dmr_console.app import TITLE, ConsoleUi
from dmr_console.components import kit
from dmr_console.components.gridslot import GridSlot
from dmr_console.components.grids import trade_grid_options
from dmr_console.fmt import DASH
from dmr_console.i18n import N_, tr, trn
from dmr_console.pages.shell import NAV_ICONS, Shell, enter

PARTS = ("state",)
FRESH_PARTS = ("state", "trades")
ALL = {"": N_("全部")}
OWNERSHIP_OPTIONS = {**ALL, "strategy": N_("策略"), "takeover": N_("接管"), "ai": "AI"}
MODEL_OPTIONS = {**ALL, **L.TRADE_MODEL_LABELS}
SIDE_OPTIONS = {**ALL, "LONG": N_("多 LONG"), "SHORT": N_("空 SHORT")}
SUBTITLE = N_("已平仓交易逐笔明细：一笔是仓位从开出到全部平掉；筛选在内核做")
EMPTY_TEXT = N_("（暂无逐笔交易）")
SHOWN_HINT = N_("表格只列出最近 {shown} 笔；要看更早的交易，请缩小时间范围或调整筛选后再查询。")


def register(console: ConsoleUi) -> None:
    @ui.page("/trades", title=f"逐笔交易 · {TITLE}")
    def trades_page():
        shell = enter(console, page="trades", parts=PARTS)
        if isinstance(shell, RedirectResponse):
            return shell
        build(shell)
        shell.start()


def localized_options(table: dict[str, str]) -> dict[str, str]:
    """下拉选项的显示文字按当前语言（模块常量保持源文；不含汉字的取值如「AI」两种语言相同）。"""
    return {key: tr(text) for key, text in table.items()}


def _metric(label: str, marker: str) -> ui.label:
    """摘要条里的一项：小标签 + 等宽数值。返回数值标签。"""
    with ui.element("div").classes("dmr-trades-sum__item"):
        ui.label(label).classes("dmr-trades-sum__label")
        return ui.label(DASH).classes("dmr-trades-sum__value dmr-num").mark(marker)


def build(shell: Shell) -> None:
    controller = shell.controller
    tz = shell.console.tz
    config = shell.console.config
    rendered = {"trades": -1}

    async def query() -> None:
        params, problem = T.trade_query(symbol=symbol.value, ownership=ownership.value, model=model.value, side=side.value,
                                        since=since.value, until=until.value, tz=tz)
        filter_error.set_text(problem)
        if problem:
            return
        await controller.refresh_trades(params)
        await shell._tick()  # noqa: SLF001 - 同一个外壳，拉完立刻重画

    async def refresh() -> None:
        await controller.refresh(PARTS)
        await controller.refresh_trades()
        await shell._tick()  # noqa: SLF001

    async def poll() -> None:
        await controller.refresh_trades_if_due(max_age_s=config.poll_interval_s * 0.8)

    header = shell.page_header(tr("逐笔交易"), tr(SUBTITLE), parts=FRESH_PARTS, icon=NAV_ICONS["trades"])
    header.title.classes("dmr-h2 dmr-page-title").mark("page-header-title", "trades-title")  # 既有标记与类名留在 h1 上
    with header.actions:
        shell.utility_button(tr("刷新"), refresh, "btn-refresh").props(remove="flat dense").props(
            "outline icon=refresh color=dmr-action-text").classes("dmr-head-btn")

    with shell.body:
        with kit.panel(marker="trades-toolbar") as toolbar:
            toolbar.root.classes("dmr-toolbar dmr-trades-toolbar")
            with ui.row().classes("items-end gap-2 dmr-toolbar__row").mark("trades-filters"):
                symbol = ui.input(tr("合约")).props("dense clearable").classes("dmr-w-symbol").mark("flt-symbol")
                ownership = ui.select(localized_options(OWNERSHIP_OPTIONS), value="", label=tr("归属")).props("dense").classes(
                    "dmr-w-select").mark("flt-ownership")
                model = ui.select(localized_options(MODEL_OPTIONS), value="", label=tr("模型")).props("dense").classes(
                    "dmr-w-select").mark("flt-model")
                side = ui.select(localized_options(SIDE_OPTIONS), value="", label=tr("方向")).props("dense").classes(
                    "dmr-w-select").mark("flt-side")
                since = ui.input(tr("开始日期（年-月-日）")).props("dense clearable").classes("dmr-w-date").mark("flt-since")
                until = ui.input(tr("结束日期（年-月-日）")).props("dense clearable").classes("dmr-w-date").mark("flt-until")
                shell.utility_button(tr("查询"), query, "btn-trades-query").props(remove="flat dense").props(
                    "outline color=dmr-action-text")  # 次要
            filter_error = ui.label("").classes("dmr-reason dmr-field-error").mark("trades-filter-error")
        error = kit.kernel_text(ui.label("").classes("dmr-part-errors dmr-kernel-text").mark("trades-error"))

        with ui.element("div").classes("dmr-trades-sum").mark("trades-summary"):
            with ui.element("div").classes("dmr-trades-sum__main"):
                loaded_label = ui.label(tr("加载中…")).classes("dmr-trades-sum__lead").mark("trades-loaded")
                net_value = _metric(tr("净盈亏合计"), "trades-net")
                rate_value = _metric(tr("胜率"), "trades-win-rate")
                split_value = _metric(tr("盈亏笔数"), "trades-split")
            with ui.element("div").classes("dmr-trades-sum__total"):
                ui.label(tr("按筛选条件")).classes("dmr-trades-sum__label")
                count = ui.label("").classes("dmr-hint dmr-trades-sum__count").mark("trades-count")
            shown_hint = ui.label("").classes("dmr-trades-sum__hint").mark("trades-shown-hint")
        shown_hint.set_visibility(False)

        if EV.is_engine(controller.state, controller.env_hint):
            # 引擎模式（§6.4 /trades）：表上方一行说明「（估）」；行由 EV.trade_rows 生成，列定义不变
            ui.label(tr(EV.TRADES_ESTIMATE_NOTE)).classes("dmr-eng-note").mark("trades-estimate-note")
            with kit.panel(flush=True, marker="trades-table") as table_panel:
                table_panel.root.classes("dmr-trades-table")
                slot = GridSlot("trades-grid", "trades-empty", EV.engine_trade_grid_options, empty_text=EMPTY_TEXT)
            # 第二阶段 C-5 第 5 条：表下注明手续费、资金费的「—」是还不知道，不是 0
            ui.label(tr(EV.TRADES_COST_NOTE)).classes("dmr-eng-note").mark("trades-cost-note")
        else:
            with kit.panel(flush=True, marker="trades-table") as table_panel:
                table_panel.root.classes("dmr-trades-table")
                slot = GridSlot("trades-grid", "trades-empty", trade_grid_options, empty_text=EMPTY_TEXT)

    def update() -> None:
        error.set_text(tr("逐笔交易：{error}").format(error=controller.errors["trades"]) if "trades" in controller.errors else "")
        if rendered["trades"] == controller.versions["trades"]:
            return
        rendered["trades"] = controller.versions["trades"]
        if EV.is_engine(controller.state, controller.env_hint):
            rows = EV.trade_rows(controller.trades, tz=tz)  # 引擎模式：估算的净盈亏带「（估）」，平仓原因未知时显示引擎原值
        else:
            rows = T.trade_rows(controller.trades, tz=tz)
        loaded = controller.loaded("trades")
        total = controller.trades.get("total") if isinstance(controller.trades, dict) else None
        truncated = isinstance(total, int) and not isinstance(total, bool) and total > len(rows)
        if truncated:
            count.set_text(tr("共 {total} 笔，显示 {shown} 笔").format(total=total, shown=len(rows)))
        else:
            count.set_text(trn("共 {n} 笔", len(rows)).format(n=len(rows)) if loaded else "")
        shown_hint.set_text(tr(SHOWN_HINT).format(shown=len(rows)) if truncated else "")
        shown_hint.set_visibility(truncated)
        texts = A.loaded_summary_texts(A.loaded_summary(controller.trades)) if loaded else None
        loaded_label.set_text(texts["loaded"] if texts else tr("加载中…"))
        net_value.set_text(texts["net"] if texts else DASH)
        net_value.classes(remove="dmr-val--up dmr-val--down")
        if texts and texts["net_sign"]:
            net_value.classes(add=f"dmr-val--{'up' if texts['net_sign'] > 0 else 'down'}")
        rate_value.set_text(texts["win_rate"] if texts else DASH)
        split_value.set_text(texts["split"] if texts else DASH)
        slot.show(rows, loaded=loaded)

    shell.add_poller(poll)
    shell.add_updater(update)
    ui.timer(0.01, lambda: controller.refresh_trades({}), once=True)  # 进页面从「无筛选」开始（上次的筛选不能悄悄留着）

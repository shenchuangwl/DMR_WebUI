"""多币种任务页（P4，接口约定 §6.5，方案 14.3）：只读。引擎每一轮对名单里每个币做了什么。

版面：页头（标题、新鲜度、刷新）→ 最近一轮的摘要 → 每个币一行的表（顺序就是内核给的顺序：名单里的在前，按首次入选时间）→
选一个币看详情（最近若干轮、这个币的下单记录、拦截记录）。

数据：``GET /engine/symbols``（页面在线时每个轮询周期拉一次；持仓变了也拉一次）；详情 ``GET /engine/symbols/{symbol}?cycles=20``
只在选了币时拉。行、文字全部由 ``engineviews`` 生成（``task_summary``、``task_rows``、``task_detail``），页面只摆元素。
缺省模式（不是引擎模式）下直接打开这个地址，只显示一句「这个页面只在引擎模式提供」，不向内核要引擎数据。
"""
from __future__ import annotations

import asyncio

from fastapi.responses import RedirectResponse
from nicegui import ui

from dmr_console import engineviews as EV
from dmr_console.app import TITLE, ConsoleUi
from dmr_console.components import kit
from dmr_console.fmt import DASH
from dmr_console.i18n import N_, tr
from dmr_console.pages.shell import ENGINE_NAV_ICONS, Shell, enter

PARTS = ("state",)
PAGE_TITLE = N_("多币种任务")
SUBTITLE = N_("引擎每一轮对名单里每个币的处理：DMR、信号、动作、止损（只读）")
ENGINE_ONLY = N_("这个页面只在引擎模式提供")
DETAIL_LABEL = N_("查看某个币的详情")
EMPTY_TEXT = N_("（引擎还没有处理过任何币）")
NONE_TEXT = N_("（无）")


def register(console: ConsoleUi) -> None:
    @ui.page("/tasks", title=f"多币种任务 · {TITLE}")
    def tasks_page():
        shell = enter(console, page="tasks", parts=PARTS)
        if isinstance(shell, RedirectResponse):
            return shell
        build(shell)
        shell.start()


def _table(spec, marker: str, no_data: str) -> ui.table:
    table = ui.table(columns=EV.table_columns(spec), rows=[], row_key="key").props(
        "dense flat bordered wrap-cells separator=cell").classes("w-full dmr-ledger").mark(marker)
    table.props["no-data-label"] = tr(no_data)
    return table


def watched_versions(controller) -> tuple[int, int]:
    """任务页盯着的两个版本号（C1 评审 C1-R3、§13.0 N6 第 3 点）：持仓、总状态；变了就重拉 ``/engine/symbols``。"""
    return controller.versions.get("positions", 0), controller.versions.get("state", 0)


def build(shell: Shell) -> None:
    controller = shell.controller
    if not EV.is_engine(controller.state, controller.env_hint):
        shell.page_header(tr(PAGE_TITLE), tr(SUBTITLE), icon=ENGINE_NAV_ICONS["tasks"])
        with shell.body:
            ui.label(tr(ENGINE_ONLY)).classes("dmr-empty").mark("engine-only")
        return
    build_engine(shell)


def build_engine(shell: Shell) -> None:
    controller = shell.controller
    tz = shell.console.tz
    config = shell.console.config
    rendered = {"symbols": -1, "symbol": -1, "watched": watched_versions(controller), "options": None, "inflight": False}

    async def refresh() -> None:
        await controller.refresh(PARTS)
        await controller.refresh_engine_symbols()
        if controller.engine_symbol_query is not None:
            await controller.refresh_engine_symbol()
        await shell._tick()  # noqa: SLF001 - 同一个外壳，拉完立刻重画

    async def poll() -> None:
        await controller.refresh_engine_symbols_if_due(max_age_s=config.poll_interval_s * 0.8)

    async def pick(symbol: str | None) -> None:
        if not symbol:
            return
        await controller.refresh_engine_symbol(symbol)
        await shell._tick()  # noqa: SLF001

    header = shell.page_header(tr(PAGE_TITLE), tr(SUBTITLE), parts=("state", "engine_symbols"), icon=ENGINE_NAV_ICONS["tasks"])
    header.title.classes("dmr-page-title")
    with header.actions:
        shell.utility_button(tr("刷新"), refresh, "btn-refresh")

    with shell.body:
        error = kit.kernel_text(ui.label("").classes("dmr-part-errors dmr-kernel-text").mark("tasks-error"))
        error.props["role"] = "status"
        summary = ui.label(tr("加载中…")).classes("dmr-eng-summary").mark("tasks-summary")
        with kit.panel(tr("各币种"), subtitle=tr(EV.TASK_TWO_SIDES_NOTE), icon="o_view_list", marker="tasks-panel", flush=True) as panel:
            panel.root.classes("dmr-eng-table")
            table = _table(EV.TASK_COLUMNS, "tasks-table", EMPTY_TEXT)
        with kit.panel(tr("单个币的详情"), icon="o_manage_search", marker="tasks-detail-panel") as detail_panel:
            symbol_select = ui.select([], label=tr(DETAIL_LABEL), on_change=lambda e: pick(e.value)).props("dense").classes(
                "dmr-w-select").mark("tasks-symbol")
            detail_error = kit.kernel_text(ui.label("").classes("dmr-part-errors dmr-kernel-text").mark("tasks-detail-error"))
            with ui.column().classes("w-full gap-2").mark("tasks-detail") as detail_box:
                detail_title = ui.label("").classes("dmr-h2").mark("tasks-detail-title")
                ui.label(tr("最近若干轮")).classes("dmr-eng-note")
                cycles_table = _table(EV.TASK_CYCLE_COLUMNS, "tasks-detail-cycles", NONE_TEXT)
                ui.label(tr("这个币的下单记录")).classes("dmr-eng-note")
                orders_table = _table(EV.ORDER_COLUMNS, "tasks-detail-orders", NONE_TEXT)
                ui.label(tr("这个币的拦截记录")).classes("dmr-eng-note")
                gates_table = _table(EV.GATE_EVENT_COLUMNS, "tasks-detail-gates", NONE_TEXT)
            detail_box.set_visibility(False)
        detail_panel.root.classes("dmr-eng-table")

    def on_row_click(event) -> None:
        args = event.args if isinstance(event.args, list) else []
        row = args[1] if len(args) > 1 and isinstance(args[1], dict) else None
        symbol = row.get("symbol") if row else None
        if isinstance(symbol, str) and symbol:
            symbol_select.set_value(symbol)

    table.on("rowClick", on_row_click)

    def show_rows() -> None:
        data = controller.engine_symbols
        loaded = controller.loaded("engine_symbols")
        rows = EV.task_rows(data, tz=tz, state=controller.state)
        summary.set_text(EV.task_summary(data, tz=tz) if loaded else tr("加载中…"))
        table.rows = EV.keyed(rows)
        table.update()
        symbols = [r["symbol"] for r in rows if r.get("symbol") and r["symbol"] != DASH]
        if rendered["options"] != symbols:
            rendered["options"] = symbols
            symbol_select.set_options(symbols, value=symbol_select.value if symbol_select.value in symbols else None)

    def show_detail() -> None:
        detail = EV.task_detail(controller.engine_symbol, tz=tz)
        detail_title.set_text(detail.symbol)
        cycles_table.rows = EV.keyed(detail.cycles)
        cycles_table.update()
        orders_table.rows = EV.keyed(detail.orders)
        orders_table.update()
        gates_table.rows = EV.keyed(detail.gate_events)
        gates_table.update()
        detail_box.set_visibility(controller.loaded("engine_symbol"))

    def update() -> None:
        error.set_text(tr("多币种任务：{error}").format(error=controller.errors["engine_symbols"])
                       if "engine_symbols" in controller.errors else "")
        detail_error.set_text(tr("详情：{error}").format(error=controller.errors["engine_symbol"])
                              if "engine_symbol" in controller.errors else "")
        if rendered["symbols"] != controller.versions["engine_symbols"]:
            rendered["symbols"] = controller.versions["engine_symbols"]
            show_rows()
        if rendered["symbol"] != controller.versions["engine_symbol"]:
            rendered["symbol"] = controller.versions["engine_symbol"]
            show_detail()
        watched = watched_versions(controller)
        if rendered["watched"] != watched:  # 持仓或总状态变了（事件帧或轮询带来的）：任务表也跟着拉一次（§6.5、N6-3）
            rendered["watched"] = watched
            if not rendered["inflight"]:  # 上一次还在途就不再叠一次（总状态每个轮询周期都可能变）
                asyncio.ensure_future(follow())

    async def follow() -> None:
        rendered["inflight"] = True
        try:
            await controller.refresh_engine_symbols()
        finally:
            rendered["inflight"] = False

    shell.add_poller(poll)
    shell.add_updater(update)
    ui.timer(0.01, controller.refresh_engine_symbols, once=True)

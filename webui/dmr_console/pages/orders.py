"""订单成交页（P4，接口约定 §6.4 ``/orders``）：只读，两个页签。

- 订单：引擎最近的下单记录（开仓、平仓、挂止损、撤止损；``GET /orders`` 的 ``system``，最近 200 条），另列一小表「交易所上的
  止损单」（``exchange_algo``，快照时间写在面板副标题）。方向、数量、币种都可能是空（撤止损的记录），显示占位。
- 成交：成交回补得到的真实成交（``GET /engine/fills?limit=200``）。演练模式下这里是空的，并写一句说明。

行全部由 ``engineviews`` 生成（``order_rows``、``algo_rows``、``fill_rows``），页面只摆元素。两部分都只在本页在线时拉。
缺省模式（不是引擎模式）下直接打开这个地址，只显示一句「这个页面只在引擎模式提供」，不向内核要数据。
"""
from __future__ import annotations

from collections.abc import Mapping

from fastapi.responses import RedirectResponse
from nicegui import ui

from dmr_console import engineviews as EV
from dmr_console.app import TITLE, ConsoleUi
from dmr_console.components import kit
from dmr_console.fmt import fmt_time
from dmr_console.i18n import N_, tr
from dmr_console.pages.shell import ENGINE_NAV_ICONS, Shell, enter

PARTS = ("state",)
PAGE_TITLE = N_("订单成交")
SUBTITLE = N_("引擎的下单记录、交易所上的止损单与真实成交（只读）")
ENGINE_ONLY = N_("这个页面只在引擎模式提供")
TABS = (("orders", N_("订单")), ("fills", N_("成交")))
NONE_TEXT = N_("（无）")


def register(console: ConsoleUi) -> None:
    @ui.page("/orders", title=f"订单成交 · {TITLE}")
    def orders_page():
        shell = enter(console, page="orders", parts=PARTS)
        if isinstance(shell, RedirectResponse):
            return shell
        build(shell)
        shell.start()


def _table(spec, marker: str) -> ui.table:
    table = ui.table(columns=EV.table_columns(spec), rows=[], row_key="key").props(
        "dense flat bordered wrap-cells separator=cell").classes("w-full dmr-ledger").mark(marker)
    table.props["no-data-label"] = tr(NONE_TEXT)
    return table


def build(shell: Shell) -> None:
    controller = shell.controller
    if not EV.is_engine(controller.state, controller.env_hint):
        shell.page_header(tr(PAGE_TITLE), tr(SUBTITLE), icon=ENGINE_NAV_ICONS["orders"])
        with shell.body:
            ui.label(tr(ENGINE_ONLY)).classes("dmr-empty").mark("engine-only")
        return
    build_engine(shell)


def build_engine(shell: Shell) -> None:
    controller = shell.controller
    tz = shell.console.tz
    config = shell.console.config
    rendered = {"orders": -1, "fills": -1}

    async def refresh() -> None:
        await controller.refresh(PARTS)
        await controller.refresh_orders()
        await controller.refresh_engine_fills()
        await shell._tick()  # noqa: SLF001 - 同一个外壳，拉完立刻重画

    async def poll() -> None:
        await controller.refresh_orders_if_due(max_age_s=config.poll_interval_s * 0.8)
        await controller.refresh_engine_fills_if_due(max_age_s=config.poll_interval_s * 0.8)

    header = shell.page_header(tr(PAGE_TITLE), tr(SUBTITLE), parts=("state", "orders", "engine_fills"),
                               icon=ENGINE_NAV_ICONS["orders"])
    header.title.classes("dmr-page-title")
    with header.actions:
        shell.utility_button(tr("刷新"), refresh, "btn-refresh")

    def switch(key: str) -> None:
        orders_box.set_visibility(key == "orders")
        fills_box.set_visibility(key == "fills")

    with shell.body:
        kit.section_tabs([(key, tr(text)) for key, text in TABS], value="orders", label=tr(PAGE_TITLE), on_change=switch,
                         marker="orders-tab")
        with ui.column().classes("w-full gap-3").mark("orders-box") as orders_box:
            orders_error = kit.kernel_text(ui.label("").classes("dmr-part-errors dmr-kernel-text").mark("orders-error"))
            orders_error.props["role"] = "status"
            with kit.panel(tr("下单记录"), subtitle=tr("最近的 200 条，新的在前"), icon="o_receipt", marker="orders-panel",
                           flush=True) as panel:
                panel.root.classes("dmr-eng-table")
                # 第二阶段 C-5 第 4 条：引擎模式另拼「下单参考价」「成交均价」「交易所订单号」三列（单独的列定义，ORDER_COLUMNS 不改）
                orders_table = _table(EV.ORDER_COLUMNS + EV.ORDER_ENGINE_COLUMNS, "orders-table")
            with kit.panel(tr("交易所上的止损单"), icon="o_shield", marker="orders-algo-panel", flush=True) as algo_panel:
                algo_panel.root.classes("dmr-eng-table")
                algo_table = _table(EV.ALGO_COLUMNS, "orders-algo-table")
        with ui.column().classes("w-full gap-3").mark("fills-box") as fills_box:
            fills_error = kit.kernel_text(ui.label("").classes("dmr-part-errors dmr-kernel-text").mark("fills-error"))
            fills_error.props["role"] = "status"
            fills_note = ui.label("").classes("dmr-eng-note").mark("fills-note")
            fills_note.set_visibility(False)
            with kit.panel(tr("真实成交"), subtitle=tr("成交回补得到的成交，最近的 200 条"), icon="o_receipt_long",
                           marker="fills-panel", flush=True) as fills_panel:
                fills_panel.root.classes("dmr-eng-table")
                fills_table = _table(EV.FILL_COLUMNS, "fills-table")
        fills_box.set_visibility(False)

    def update() -> None:
        orders_error.set_text(tr("订单：{error}").format(error=controller.errors["orders"]) if "orders" in controller.errors else "")
        fills_error.set_text(tr("成交：{error}").format(error=controller.errors["engine_fills"])
                             if "engine_fills" in controller.errors else "")
        note = EV.fills_note(controller.state)
        fills_note.set_text(note)
        fills_note.set_visibility(bool(note))
        if rendered["orders"] != controller.versions["orders"]:
            rendered["orders"] = controller.versions["orders"]
            orders_table.rows = EV.keyed(EV.order_rows(controller.orders, tz=tz))
            orders_table.update()
            algo_table.rows = EV.keyed(EV.algo_rows(controller.orders, tz=tz))
            algo_table.update()
            data = controller.orders if isinstance(controller.orders, Mapping) else {}
            at = data.get("snapshot_ms")
            algo_panel.set_subtitle(tr("交易所快照 · {time}").format(time=fmt_time(at, tz)) if isinstance(at, int) else "")
        if rendered["fills"] != controller.versions["engine_fills"]:
            rendered["fills"] = controller.versions["engine_fills"]
            fills_table.rows = EV.keyed(EV.fill_rows(controller.engine_fills, tz=tz))
            fills_table.update()

    shell.add_poller(poll)
    shell.add_updater(update)
    ui.timer(0.01, controller.refresh_orders, once=True)
    ui.timer(0.02, controller.refresh_engine_fills, once=True)

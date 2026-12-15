"""总览页（v3 工作台）：页头（标题、副标题、新鲜度、「刷新」）→ 六个指标块（权益、可用保证金、资金利用率、未实现盈亏合计、
持仓计数、日亏损余量）→「统一操作」面板（四个统一操作 + 模型切换，按 /state.allowed 与席位置灰，下面写明当前模型下的含义与
禁用原因；「重新恢复」在内核恢复中才出现）→「风控余量」与「持仓快照」并排 →「状态与可执行操作」表 →「最近告警」→「口径说明」。
置灰只是提示，内核强制。常驻状态条在外壳里。

P-93：五个操作按钮带前置图标（名字不变）；「最近告警」标题栏右侧一个「查看全部」链接，指向操作日志页的告警表
（``/oplog?section=alerts``，见 oplog.py）。

数值只格式化；派生指标只用 ``riskviews`` 的函数（Decimal），口径写在页面底部的「口径说明」。余量条、语义小表格等局部组件与
风险中心共用（``pages/risk.py``）。内核给的含义、原因原样显示，承载它们的元素标 ``lang=zh-CN`` 或 ``dmr-kernel-text``。
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from fastapi.responses import RedirectResponse
from nicegui import ui
from nicegui.elements.mixins.text_element import TextElement

from dmr_console import engineviews as EV
from dmr_console import labels as L
from dmr_console import riskviews as R
from dmr_console.app import TITLE, ConsoleUi
from dmr_console.components import kit
from dmr_console.components.gridslot import GridSlot
from dmr_console.fmt import DASH, fmt_money, fmt_signed_money, sign_of
from dmr_console.i18n import N_, tr, trn
from dmr_console.pages.risk import (BoxState, HeadroomList, MiniTable, account_subs, kernel_alert_grid_options, notes_list, part_status,
                                    set_kernel_lang, side_cell)
from dmr_console.pages.shell import Shell, enter
from dmr_console import operations as O
from dmr_console.components.opdialogs import OpDialogs
from dmr_console.components.theme import OPERATION_ICONS, with_icon
from dmr_console.pages.oplog import ALERTS_SECTION
from dmr_console.state import OPERATION_ORDER, allowed_rows

PARTS = ("state", "alerts", "positions", "external")  # 部分平仓的选仓弹窗要用持仓列表；持仓快照与未实现盈亏合计另计外部持仓
RECENT_ALERTS = 8
PAGE_TITLE = N_("总览")
SUBTITLE = N_("账户、风控余量、持仓与统一操作一览")
ALLOWED_COLUMNS = [  # 前两列定宽（列名不变）：不同数据下三列左边界不动；原因一列是内核原文
    {"name": "label", "label": N_("操作"), "field": "label", "align": "left", "headerStyle": "width: 160px", "style": "width: 160px"},
    {"name": "text", "label": N_("当前"), "field": "text", "align": "left", "headerStyle": "width: 96px", "style": "width: 96px"},
    {"name": "reason", "label": N_("原因 / 说明"), "field": "reason", "align": "left", "classes": "dmr-kernel-text"},
]
OVERVIEW_NOTES = ("margin", "unrealized", "headroom", "leaders")
VALUE_TONES = {1: "up", -1: "down", 0: "flat"}


@dataclass
class _OpView:
    button: ui.button
    meaning: ui.label
    reason: ui.label


def _allowed_table_rows(state: object) -> list[dict]:
    return [{"key": r["key"], "label": r["label"], "text": r["text"], "reason": " ".join(x for x in (r["reason"], r["note"]) if x) or "—"}
            for r in allowed_rows(state)]


def kernel_meaning(state: Any, key: str) -> bool:
    """这个操作的含义是不是内核给的原文（``button_meanings``）；模型切换没有时用的是控制台自己的说明。"""
    meanings = state.get("button_meanings") if isinstance(state, Mapping) else None
    return isinstance(meanings, Mapping) and isinstance(meanings.get(key), str) and bool(meanings.get(key))


def count_texts(counts: Mapping[str, int | None]) -> tuple[str, str]:
    """「持仓」指标块的主值与副值（取自 /state 的计数）：托管数；无保护、外部、待确认。没有数时为破折号。"""
    def num(key: str) -> str:
        value = counts.get(key)
        return DASH if value is None else str(value)

    return (tr("托管 {n}").format(n=num("managed")),
            tr("无保护 {unprotected} · 外部 {external} · 待确认 {pending}").format(
                unprotected=num("unprotected"), external=num("external"), pending=num("pending")))


def register(console: ConsoleUi) -> None:
    @ui.page("/", title=f"总览 · {TITLE}")
    def overview_page():
        shell = enter(console, page="overview", parts=PARTS)
        if isinstance(shell, RedirectResponse):
            return shell
        build(shell)
        shell.start()


def symbol_cell(row: Mapping[str, Any]) -> None:
    """持仓快照的合约格：合约（粗体）+ 下一行的状态（托管中、待确认……）。"""
    TextElement(tag="span", text=str(row.get("symbol", DASH))).classes("dmr-mt__strong")
    TextElement(tag="span", text=str(row.get("status", DASH))).classes("dmr-mt__sub")


def pnl_cell(row: Mapping[str, Any]) -> None:
    sign = row.get("pnl_sign")
    tone = "dmr-pos" if sign == 1 else "dmr-neg" if sign == -1 else ""
    TextElement(tag="span", text=str(row.get("pnl", DASH))).classes(f"dmr-num {tone}".strip())


def protection_cell(row: Mapping[str, Any]) -> None:
    kit.badge(str(row.get("protection", DASH)), tone=str(row.get("protection_tone", "neutral")))


def build(shell: Shell) -> None:
    controller = shell.controller
    dialogs = OpDialogs(shell)
    openers = {"start": dialogs.open_start, "stop": dialogs.open_stop, "partial_close": dialogs.open_pick_partial,
               "close_all": dialogs.open_close_all, "switch": dialogs.open_switch}
    ops: dict[str, _OpView] = {}
    rendered: dict[str, Any] = {"state": -1, "alerts": -1, "positions": None}

    header = shell.page_header(tr(PAGE_TITLE), tr(SUBTITLE), icon="o_space_dashboard")
    with header.actions:
        shell.utility_button(tr("刷新"), shell.refresh_now, "btn-refresh").classes("dmr-ov-refresh")

    engine_tiles: dict[str, kit.KpiTile] = {}
    with shell.body:
        with kit.kpi_grid(marker="ov-kpis").classes("dmr-ov-kpis"):
            if EV.is_engine(controller.state, controller.env_hint):
                # 引擎模式（§6.4）：「资金利用率」换成「总杠杆」、「日亏损余量」换成「当日开仓」，另加已用名额、引擎状态、最近一轮
                titles = {card.key: card.title for card in EV.overview_cards(controller.state, now_ms=shell.console.clock.now_ms(),
                                                                               tz=shell.console.tz)}
                equity = kit.kpi_tile(tr("权益"), icon="o_account_balance", marker="ov-kpi-equity")
                available = kit.kpi_tile(tr("可用保证金"), icon="o_account_balance_wallet", marker="ov-kpi-available")
                engine_tiles["leverage"] = kit.kpi_tile(titles["leverage"], icon="o_speed", marker="ov-kpi-leverage")
                pnl = kit.kpi_tile(tr("未实现盈亏合计"), icon="o_show_chart", marker="ov-kpi-pnl")
                positions = kit.kpi_tile(tr("持仓"), icon="o_layers", marker="ov-kpi-positions")
                for key, icon in (("opens_today", "o_add_task"), ("slots", "o_event_seat"), ("engine", "o_memory"),
                                  ("cycle", "o_update")):
                    engine_tiles[key] = kit.kpi_tile(titles[key], icon=icon, marker=f"ov-kpi-{key}")
            else:
                equity = kit.kpi_tile(tr("权益"), icon="o_account_balance", marker="ov-kpi-equity")
                available = kit.kpi_tile(tr("可用保证金"), icon="o_account_balance_wallet", marker="ov-kpi-available")
                usage = kit.kpi_tile(tr("资金利用率"), icon="o_data_usage", marker="ov-kpi-usage")
                pnl = kit.kpi_tile(tr("未实现盈亏合计"), icon="o_show_chart", marker="ov-kpi-pnl")
                positions = kit.kpi_tile(tr("持仓"), icon="o_layers", marker="ov-kpi-positions")
                daily = kit.kpi_tile(tr("日亏损余量"), icon="o_shield", marker="ov-kpi-daily")

        with kit.panel(tr("统一操作"), subtitle=tr("置灰只是提示，以内核校验为准"), icon="o_tune", marker="ov-panel-ops") as ops_panel:
            ops_panel.root.classes(add="dmr-ov-ops-panel")
            with ops_panel.actions:
                recover_message = ui.label("").classes("dmr-reason dmr-ov-recover-message").mark("recover-message")
                recover = ui.button(tr("重新恢复"), on_click=lambda: do_recover()).props("no-caps outline color=dmr-warn-text").classes(
                    "dmr-btn-warn").mark("btn-recover")  # 次要·警示：琥珀描边 + 左侧粗条
                recover.set_visibility(False)
            with ui.row().classes("dmr-ops dmr-ov-ops w-full"):
                for key in OPERATION_ORDER:
                    with ui.card().classes(f"dmr-op dmr-ov-op dmr-ov-op--{key}").props("flat bordered"):
                        danger = key == "close_all"  # 外观层级：一键全部平仓为危险，其余四个为主要
                        button = ui.button(tr(L.OPERATION_LABELS[key]), on_click=openers[key]).props(
                            "no-caps unelevated " + ("color=dmr-danger text-color=dmr-on-danger" if danger else "color=dmr-action text-color=dmr-on-action")
                        ).classes("dmr-btn-danger" if danger else "").mark(f"btn-{key}")
                        with_icon(button, OPERATION_ICONS[key])
                        button.disable()
                        meaning = ui.label("").classes("dmr-meaning").mark(f"meaning-{key}")
                        reason = ui.label("").classes("dmr-reason").mark(f"reason-{key}")
                        ops[key] = _OpView(button, meaning, reason)
            if EV.is_engine(controller.state, controller.env_hint):
                # 第二阶段 C-5 第 6 条：操作面板下四行操作说明（暂停新开仓、停止并清仓、紧急停止、停引擎进程）
                with ui.column().classes("w-full gap-0").mark("ov-engine-op-notes"):
                    for index, note in enumerate(EV.OVERVIEW_OP_NOTES, start=1):
                        ui.label(tr(note)).classes("dmr-eng-note").mark(f"ov-engine-op-note-{index}")

        with ui.element("div").classes("dmr-ov-split"):
            if EV.is_engine(controller.state, controller.env_hint):
                # 引擎模式：原策略的日亏损、回撤、日交易次数限额不生效（KB-01），这一块只写明这一点并指向风险中心
                with kit.panel(tr("风控余量"), icon="o_speed", marker="ov-panel-headroom") as headroom_panel:
                    with headroom_panel.actions:
                        ui.link(tr("查看风险中心"), "/risk").classes("dmr-more-link").mark("ov-risk-link")
                    ui.label(tr(EV.RISK_FOOTER)).classes("dmr-eng-note").mark("ov-engine-risk-note")
                headroom = None
            else:
                with kit.panel(tr("风控余量"), subtitle=tr("文字与语气同状态条"), icon="o_speed", marker="ov-panel-headroom") as headroom_panel:
                    with headroom_panel.actions:
                        ui.link(tr("查看风险中心"), "/risk").classes("dmr-more-link").mark("ov-risk-link")
                    headroom = HeadroomList(marker="ov-headroom")
            with kit.panel(tr("持仓快照"), subtitle=tr("按未实现盈亏的绝对值取前 {n} 个").format(n=R.LEADERS), icon="o_view_list",
                           marker="ov-panel-positions", flush=True) as snapshot_panel:
                with snapshot_panel.actions:
                    positions_count = ui.label("").classes("dmr-ov-count dmr-num").mark("ov-positions-count")
                    positions_count.set_visibility(False)
                    ui.link(tr("查看全部持仓"), "/positions").classes("dmr-more-link").mark("ov-positions-link")
                snapshot_state = BoxState(marker="ov-snapshot", lines=5)
                snapshot_state.root.classes(add="dmr-box-pad")
                snapshot = MiniTable([("symbol", tr("合约"), "left"), ("side", tr("方向"), "left"), ("pnl", tr("未实现盈亏"), "right"),
                                      ("protection", tr("保护"), "left")],
                                     marker="ov-snapshot-table", caption=tr("持仓快照"),
                                     cells={"symbol": symbol_cell, "side": side_cell, "pnl": pnl_cell, "protection": protection_cell})
                snapshot.root.classes(add="dmr-ov-snapshot")
                snapshot.root.set_visibility(False)

        with kit.panel(tr("状态与可执行操作"), subtitle=tr("内核对每个操作的判定；原因为内核原文"), icon="o_rule",
                       marker="ov-panel-allowed", flush=True) as allowed_panel:
            allowed_panel.root.classes(add="dmr-ov-allowed-panel")
            allowed_table = ui.table(columns=[{**c, "label": tr(c["label"])} for c in ALLOWED_COLUMNS], rows=[], row_key="key").props(
                "dense flat bordered separator=cell").classes("w-full dmr-ledger").mark("allowed-table")
        with kit.panel(tr("最近告警"), icon="o_notifications", marker="ov-panel-alerts", flush=True) as alerts_panel:
            alerts_panel.root.classes(add="dmr-grid-panel")
            alerts_panel.head.classes(add="dmr-section-head")
            with alerts_panel.actions:
                ui.link(tr("查看全部"), f"/oplog?section={ALERTS_SECTION}").classes("dmr-more-link").mark("alerts-view-all")  # 不新增路由
            alerts = GridSlot("alerts-grid", "alerts-empty", kernel_alert_grid_options, empty_text=N_("（暂无告警）"))

        with kit.panel(tr("口径说明"), icon="o_info", marker="ov-panel-method"):
            notes_list(R.method_notes(*OVERVIEW_NOTES), marker="ov-method")

    async def do_recover() -> None:
        outcome = await controller.actions.call("recover", "/ops/recover", O.recover_payload)
        recover_message.set_text(tr("已请求重新恢复") if outcome.ok else outcome.text)
        set_kernel_lang(recover_message, not outcome.ok)  # 失败时是内核原因（前缀按当前语言）

    def update_engine_kpis(state: Any) -> None:
        """引擎模式的指标块：权益、可用保证金、持仓与缺省模式同一写法；另外五张卡片的文字由 ``EV.overview_cards`` 给出。"""
        eq, avail = R.account(state)
        equity_sub, available_sub, _ = account_subs(state)
        equity.set_value(fmt_money(eq) if eq is not None else DASH, sub=equity_sub)
        available.set_value(fmt_money(avail) if avail is not None else DASH, sub=available_sub)
        counts = R.position_counts(state)
        value, sub = count_texts(counts)
        tone = R.counts_tone(counts)
        positions.set_value(value if tone != "unknown" else DASH, sub=sub if tone != "unknown" else "",
                            value_tone="danger" if (counts.get("unprotected") or 0) > 0 else "neutral", tone=tone)
        for card in EV.overview_cards(state, now_ms=shell.console.clock.now_ms(), tz=shell.console.tz):
            tile = engine_tiles.get(card.key)
            if tile is not None:
                tile.set_value(card.value, sub=card.sub, tone=card.tone)

    def update_kpis(state: Any, items: list[dict]) -> None:
        if EV.is_engine(controller.state, controller.env_hint):
            update_engine_kpis(state)
            return
        eq, avail = R.account(state)
        equity_sub, available_sub, _ = account_subs(state)
        equity.set_value(fmt_money(eq) if eq is not None else DASH, sub=equity_sub)
        available.set_value(fmt_money(avail) if avail is not None else DASH, sub=available_sub)
        usage.set_value(R.fmt_ratio(R.margin_usage(state)), sub=tr("已用保证金 ÷ 权益"))
        counts = R.position_counts(state)
        value, sub = count_texts(counts)
        tone = R.counts_tone(counts)
        positions.set_value(value if tone != "unknown" else DASH, sub=sub if tone != "unknown" else "",
                            value_tone="danger" if (counts.get("unprotected") or 0) > 0 else "neutral", tone=tone)
        remaining, limit = R.daily_loss_headroom(state)
        tones = {item["key"]: item["tone"] for item in items}
        daily.set_value(fmt_money(remaining) if remaining is not None else DASH,
                        sub=(tr("USDT · 限额 {limit}").format(limit=fmt_money(limit)) if limit is not None else "USDT")
                        if remaining is not None else "",
                        tone=tones.get("margin_daily_loss", "unknown") if items else "neutral")

    def update_positions() -> None:
        status, reason = part_status(controller, ("positions", "external"))
        key = (status, controller.versions["positions"], controller.versions["external"], reason)
        if rendered["positions"] == key:
            return
        rendered["positions"] = key
        ready = status == "ready"
        total, counted = R.unrealized_total(controller.positions, controller.external) if ready else (None, 0)
        pnl.set_value(fmt_signed_money(total) if total is not None else DASH,
                      sub=trn("USDT · {n} 个持仓", counted).format(n=counted) if total is not None else "",
                      value_tone=VALUE_TONES.get(sign_of(total), "neutral") if total is not None else "neutral")
        rows, count = R.pnl_leaders(controller.positions, controller.external) if ready else ([], 0)
        positions_count.set_text(trn("共 {n} 个持仓", count).format(n=count) if ready and rows else "")
        positions_count.set_visibility(ready and bool(rows))
        if status == "error":
            snapshot_state.show("error", tr("持仓暂时读不到"), reason, kernel=True)
        elif status == "loading":
            snapshot_state.show("loading")
        elif not rows:
            snapshot_state.show("empty", tr("当前没有持仓"), tr("登记持仓、待确认与外部持仓都为空。"))
        else:
            snapshot_state.show("none")
        snapshot.root.set_visibility(ready and bool(rows))
        if ready and rows:
            snapshot.set_rows(rows)

    def update() -> None:
        state = controller.state
        show_recover = O.needs_recover(state)
        recover.set_visibility(show_recover)
        recover.enabled = show_recover and not controller.link.status.lost and O.seat_actions(state) == ("release",)
        for key, button_state in controller.buttons().items():
            view = ops[key]
            view.button.enabled = button_state.enabled
            view.meaning.set_text(button_state.meaning or "—")
            view.reason.set_text("" if button_state.enabled else button_state.reason)
            set_kernel_lang(view.meaning, kernel_meaning(state, key))
            set_kernel_lang(view.reason, not button_state.enabled and bool(button_state.kernel_reason)
                            and button_state.reason == button_state.kernel_reason)
        if EV.is_engine(controller.state, controller.env_hint) or headroom is None:
            items: list[dict] = []
        else:
            items = headroom.update(state, loaded=controller.loaded("state"))
        update_kpis(state, items)
        if rendered["state"] != controller.versions["state"]:
            rendered["state"] = controller.versions["state"]
            allowed_table.rows = _allowed_table_rows(controller.state)
            allowed_table.update()
        update_positions()
        if rendered["alerts"] != controller.versions["alerts"]:
            rendered["alerts"] = controller.versions["alerts"]
            alerts.show(controller.alert_rows()[:RECENT_ALERTS], loaded=controller.loaded("alerts"))

    shell.add_updater(update)

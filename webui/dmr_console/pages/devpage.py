"""替身开发工具页（只在 env=standin 显示）：测试造仓、模拟手动下单、故障开关、价格覆盖。

- 测试造仓走内核的 ``/dev/test_open``（要席位）；其余直接调替身交易所（令牌 ``var/standin/manual.token``，地址 ``DMR_STANDIN_URL``）。
- 页面始终醒目标注「替身环境 · 非真实交易」；环境不是替身时只显示一句说明，不放任何工具。
- 每个操作在控制台日志留一行，页面下方也列出最近的操作。

v3（只改外观与结构；请求、参数、按钮与日志行的中文逐字不变）：页头（标题、说明、更新时间）；替身横幅保留在正文最前；
指标块（已打开的故障开关、本页操作条数）；每组工具一个面板，面板标题即原来的卡片标题（端到端测试按它定位），
「模拟手动下单」绕过内核，面板用警示色；宽屏两列。控制台文字一律 ``tr``；日志行里有替身与内核的原文，承载元素标
``dmr-kernel-text``。
"""
from __future__ import annotations

import logging
from collections import deque

from fastapi.responses import RedirectResponse
from nicegui import ui

from dmr_console import operations as O
from dmr_console.app import TITLE, ConsoleUi
from dmr_console.components import kit
from dmr_console.devtools import (ALGO_KINDS, DIRECTIONS, FAULT_KEYS, FAULT_LABELS, ORDER_ACTIONS, StandinError)
from dmr_console.i18n import N_, tr
from dmr_console.pages.shell import Shell, enter
from dmr_console.state import STANDIN_BANNER

log = logging.getLogger(__name__)

PARTS = ("state",)
LOG_LINES = 30
DEFAULT_SYMBOL = "BTCUSDT"
UNAVAILABLE = N_("开发工具只在替身环境可用")
NO_DEV = N_("没有配置替身交易所客户端")
PAGE_TITLE = N_("替身开发")
# 页头说明：不能含卡片标题里的「模拟手动下单」「测试造仓（走内核」「信号注入（走内核」（端到端测试按这些文字唯一定位所在卡片）
PAGE_HINT = N_("替身环境专用的演练工具：造仓、注入信号、手动下单、故障开关与价格覆盖；这里的操作都不是真实交易。")
TEST_OPEN_TITLE = N_("测试造仓（走内核 /dev/test_open，需要操作席位）")
INJECT_TITLE = N_("信号注入（走内核 /dev/inject_signal，需要操作席位）")
INJECT_HINT = N_("构造一次当根已收盘 K 线的信号，走与自然信号完全相同的预检与提交路径；不改任何 K 线数据。")
MANUAL_TITLE = N_("模拟手动下单（直接调替身交易所，绕过内核）")
FAULTS_TITLE = N_("故障开关（替身 /dev/faults）")
PRICE_TITLE = N_("价格覆盖（替身 /dev/price_override）")
LOG_TITLE = N_("最近的开发操作")
SYMBOL_LABEL = N_("合约")


def register(console: ConsoleUi) -> None:
    @ui.page("/dev", title=f"替身开发 · {TITLE}")
    def dev_page():
        shell = enter(console, page="dev", parts=PARTS)
        if isinstance(shell, RedirectResponse):
            return shell
        build(shell)
        shell.start()


def _secondary(button: ui.button) -> ui.button:
    """次要按钮（描边）：只换外观。"""
    return button.props(remove="flat dense").props("outline color=dmr-action-text")


def build(shell: Shell) -> None:
    controller = shell.controller
    console = shell.console
    lines: deque[str] = deque(maxlen=LOG_LINES)
    state = {"direction": "LONG", "faults_loaded": False, "ops": 0}
    inject = {"short_cross": "up", "long_trend": "bullish"}
    switches: dict[str, ui.switch] = {}

    shell.page_header(tr(PAGE_TITLE), tr(PAGE_HINT), icon="o_construction")
    with shell.body:
        ui.label(tr(STANDIN_BANNER)).classes("dmr-standin-tag dmr-dev-banner").mark("dev-banner")
        unavailable = ui.label(tr(UNAVAILABLE)).classes("dmr-empty").mark("dev-unavailable")
        with kit.kpi_grid(marker="dev-kpis", dense=True) as kpi_box:
            faults_tile = kit.kpi_tile(tr("已打开的故障开关"), sub=tr("共 {n} 个").format(n=len(FAULT_KEYS)), marker="dev-kpi-faults")
            ops_tile = kit.kpi_tile(tr("本页操作"), "0", sub=tr("列出最近 {n} 条").format(n=LOG_LINES), marker="dev-kpi-ops")
        content = ui.column().classes("w-full gap-3 dmr-dev-grid dmr-dev-panels").mark("dev-content")
        content.set_visibility(False)
        kpi_box.set_visibility(False)

    def note(text: str) -> None:
        log.info("开发工具 %s", text)
        lines.appendleft(text)
        log_label.set_text("\n".join(lines))
        state["ops"] += 1
        ops_tile.set_value(str(state["ops"]))

    def show_fault_count() -> None:
        opened = sum(1 for switch in switches.values() if switch.value)
        faults_tile.set_value(str(opened))
        faults_tile.set_tone("warn" if opened else "neutral")

    async def dev_call(what: str, call) -> dict | None:
        if console.dev is None:
            note(tr("{what} 失败：{reason}").format(what=what, reason=tr(NO_DEV)))
            return None
        try:
            result = await call(console.dev)
        except StandinError as exc:
            note(tr("{what} 失败：{reason}").format(what=what, reason=exc))
            return None
        except ValueError as exc:
            note(tr("{what} 参数不合法：{reason}").format(what=what, reason=exc))
            return None
        note(tr("{what} 成功").format(what=what))
        return result

    def has_seat() -> bool:
        seat = controller.state.get("seat") if isinstance(controller.state, dict) else None
        return isinstance(seat, dict) and seat.get("mine") is True

    with content:
        with kit.panel(tr(TEST_OPEN_TITLE), icon="o_add_box", marker="dev-panel-test-open") as test_panel:
            test_panel.root.classes("dmr-dev-panel")
            with ui.row().classes("dmr-dev-fields"):
                symbol = ui.input(tr(SYMBOL_LABEL), value=DEFAULT_SYMBOL).props("dense").classes("dmr-w-input").mark("dev-symbol")
                notional = ui.input(tr("名义金额（USDT）"), value="100").props("dense").classes("dmr-w-input").mark("dev-notional")
            with ui.row().classes("dmr-dev-actions"):
                for side in DIRECTIONS:
                    async def test_open(side=side) -> None:
                        outcome = await controller.actions.call(
                            "dev.test_open", "/dev/test_open", lambda op: O.test_open_payload(op, symbol.value.strip(), side, notional.value.strip()))
                        note(tr("测试造仓 {symbol} {side} {notional}：{result}").format(
                            symbol=symbol.value.strip(), side=side, notional=notional.value.strip(),
                            result=O.intent_result_text(outcome.status, outcome.result) if outcome.ok else outcome.text))

                    _secondary(shell.utility_button(tr("测试造仓 · {direction}").format(direction=tr(DIRECTIONS[side])), test_open,
                                                    f"dev-test-open-{side}"))  # 次要

        with kit.panel(tr(INJECT_TITLE), icon="o_bolt", marker="dev-panel-inject") as inject_panel:
            inject_panel.root.classes("dmr-dev-panel")
            ui.label(tr(INJECT_HINT)).classes("dmr-hint")
            i_symbol = ui.input(tr(SYMBOL_LABEL), value=DEFAULT_SYMBOL).props("dense").classes("dmr-w-input").mark("dev-inject-symbol")
            with ui.element("div").classes("dmr-dev-choice"):
                ui.label(tr("短周期")).classes("dmr-hint")
                cross_label = ui.label("").classes("dmr-dev-chosen").mark("dev-inject-cross-label")
                with ui.row().classes("dmr-dev-actions"):
                    for cross, name in O.SHORT_CROSS_LABELS.items():
                        ui.button(tr(name), on_click=lambda c=cross: set_inject("short_cross", c)).props(
                            "dense no-caps outline color=dmr-action-text").mark(f"dev-inject-cross-{cross}")  # 次要（紧凑）
            with ui.element("div").classes("dmr-dev-choice"):
                ui.label(tr("长周期趋势")).classes("dmr-hint")
                trend_label = ui.label("").classes("dmr-dev-chosen").mark("dev-inject-trend-label")
                with ui.row().classes("dmr-dev-actions"):
                    for trend, name in O.LONG_TREND_LABELS.items():
                        ui.button(tr(name), on_click=lambda t=trend: set_inject("long_trend", t)).props(
                            "dense no-caps outline color=dmr-action-text").mark(f"dev-inject-trend-{trend}")  # 次要（紧凑）

            def set_inject(key: str, value: str) -> None:
                inject[key] = value
                cross_label.set_text(tr("短周期：{value}").format(value=tr(O.SHORT_CROSS_LABELS[inject["short_cross"]])))
                trend_label.set_text(tr("长周期趋势：{value}").format(value=tr(O.LONG_TREND_LABELS[inject["long_trend"]])))

            set_inject("short_cross", "up")

            async def inject_signal() -> None:
                name = i_symbol.value.strip()
                cross, trend = inject["short_cross"], inject["long_trend"]
                outcome = await controller.actions.call(
                    "dev.inject_signal", "/dev/inject_signal", lambda op: O.inject_signal_payload(op, name, cross, trend))
                note(tr("信号注入 {symbol} 短周期{cross} 长周期{trend}：{result}").format(
                    symbol=name, cross=tr(O.SHORT_CROSS_LABELS[cross]), trend=tr(O.LONG_TREND_LABELS[trend]),
                    result=O.intent_result_text(outcome.status, outcome.result) if outcome.ok else outcome.text))

            _secondary(shell.utility_button(tr("注入信号"), inject_signal, "dev-inject-submit", extra_enabled=has_seat))  # 次要

        # 绕过内核：警示色面板（左侧 6px 警示色双线），整行宽
        with kit.panel(tr(MANUAL_TITLE), icon="o_warning", marker="dev-panel-manual", tone="warn") as manual_panel:
            manual_panel.root.classes("dmr-dev-panel dmr-card-bypass")
            with ui.row().classes("dmr-dev-fields"):
                m_symbol = ui.input(tr(SYMBOL_LABEL), value=DEFAULT_SYMBOL).props("dense").classes("dmr-w-input").mark("dev-m-symbol")
                qty = ui.input(tr("数量"), value="0.01").props("dense").classes("dmr-w-input").mark("dev-m-qty")
                trigger = ui.input(tr("触发价（止损 / 止盈）")).props("dense").classes("dmr-w-input").mark("dev-m-trigger")
            direction_label = ui.label("").classes("dmr-dev-chosen").mark("dev-dir-label")

            def set_direction(direction: str) -> None:
                state["direction"] = direction
                direction_label.set_text(tr("持仓方向：{direction}").format(direction=tr(DIRECTIONS[direction])))

            set_direction("LONG")
            with ui.row().classes("dmr-dev-actions"):
                for direction, name in DIRECTIONS.items():
                    ui.button(tr(name), on_click=lambda d=direction: set_direction(d)).props(
                        "dense no-caps outline color=dmr-action-text").mark(f"dev-dir-{direction}")  # 次要（紧凑）
            with ui.row().classes("dmr-dev-actions"):
                for action, name in ORDER_ACTIONS.items():
                    async def order(action=action, name=name) -> None:
                        d = state["direction"]
                        await dev_call(tr("手动{action} {symbol} {direction} 数量 {qty}").format(
                            action=tr(name), symbol=m_symbol.value.strip(), direction=d, qty=qty.value.strip()),
                            lambda dev: dev.manual_order(action, m_symbol.value.strip(), d, qty.value.strip()))

                    ui.button(tr(name), on_click=order).props("no-caps outline color=dmr-warn-text").classes("dmr-btn-warn").mark(
                        f"dev-order-{action}")  # 次要·警示：绕过内核
                for kind, name in ALGO_KINDS.items():
                    async def algo(kind=kind, name=name) -> None:
                        d = state["direction"]
                        await dev_call(tr("手动挂{kind} {symbol} {direction} 触发价 {trigger}").format(
                            kind=tr(name), symbol=m_symbol.value.strip(), direction=d, trigger=trigger.value.strip()),
                            lambda dev: dev.manual_algo(kind, m_symbol.value.strip(), d, trigger.value.strip()))

                    ui.button(tr("挂{kind}").format(kind=tr(name)), on_click=algo).props("no-caps outline color=dmr-warn-text").classes(
                        "dmr-btn-warn").mark(f"dev-algo-{kind}")  # 次要·警示：绕过内核

        with kit.panel(tr(FAULTS_TITLE), icon="o_report_problem", marker="dev-panel-faults") as faults_panel:
            faults_panel.root.classes("dmr-dev-panel")

            def show_faults(data: dict | None) -> None:
                faults = data.get("faults") if isinstance(data, dict) else None
                if not isinstance(faults, dict):
                    return
                for key, switch in switches.items():
                    cfg = faults.get(key)
                    if isinstance(cfg, dict):
                        switch.set_value(cfg.get("enabled") is True)
                show_fault_count()

            async def refresh_faults() -> None:
                show_faults(await dev_call(tr("读取故障开关"), lambda dev: dev.faults()))

            async def reset_faults() -> None:
                show_faults(await dev_call(tr("故障开关全部复位"), lambda dev: dev.reset_faults()))

            with ui.element("div").classes("dmr-dev-switches"):
                for key in FAULT_KEYS:
                    async def toggle(event, key=key) -> None:
                        show_fault_count()
                        if state.get("syncing"):
                            return
                        text = tr("故障开关 {fault} 打开") if event.value else tr("故障开关 {fault} 关闭")
                        await dev_call(text.format(fault=tr(FAULT_LABELS[key])), lambda dev: dev.set_fault(key, bool(event.value)))

                    switches[key] = ui.switch(tr(FAULT_LABELS[key]), on_change=toggle).mark(f"dev-fault-{key}")
            with ui.row().classes("dmr-dev-actions"):
                ui.button(tr("读取当前开关"), on_click=refresh_faults).props("dense no-caps flat").mark("dev-faults-refresh")
                ui.button(tr("全部复位"), on_click=reset_faults).props("dense no-caps flat").mark("dev-faults-reset")

        with kit.panel(tr(PRICE_TITLE), icon="o_price_change", marker="dev-panel-price") as price_panel:
            price_panel.root.classes("dmr-dev-panel")
            with ui.row().classes("dmr-dev-fields"):
                p_symbol = ui.input(tr(SYMBOL_LABEL), value=DEFAULT_SYMBOL).props("dense").classes("dmr-w-input").mark("dev-p-symbol")
                p_price = ui.input(tr("价格")).props("dense").classes("dmr-w-input").mark("dev-p-price")
                p_pct = ui.input(tr("或涨跌百分比（如 -3）")).props("dense").classes("dmr-w-input").mark("dev-p-pct")

            async def set_price() -> None:
                await dev_call(tr("价格覆盖 {symbol} 价格 {price}").format(symbol=p_symbol.value.strip(), price=p_price.value.strip()),
                               lambda dev: dev.price_override(p_symbol.value.strip(), price=p_price.value.strip()))

            async def set_pct() -> None:
                await dev_call(tr("价格覆盖 {symbol} 涨跌 {pct}%").format(symbol=p_symbol.value.strip(), pct=p_pct.value.strip()),
                               lambda dev: dev.price_override(p_symbol.value.strip(), pct=p_pct.value.strip()))

            async def clear_price() -> None:
                await dev_call(tr("清除价格覆盖 {symbol}").format(symbol=p_symbol.value.strip()),
                               lambda dev: dev.price_override(p_symbol.value.strip(), clear=True))

            with ui.row().classes("dmr-dev-actions"):
                ui.button(tr("按价格覆盖"), on_click=set_price).props("no-caps outline color=dmr-action-text").mark("dev-price-set")  # 次要
                ui.button(tr("按涨跌覆盖"), on_click=set_pct).props("no-caps outline color=dmr-action-text").mark("dev-price-pct")  # 次要
                ui.button(tr("清除覆盖"), on_click=clear_price).props("no-caps flat").mark("dev-price-clear")

        with kit.panel(tr(LOG_TITLE), icon="o_history", marker="dev-panel-log") as log_panel:
            log_panel.root.classes("dmr-dev-panel dmr-dev-log-panel")
            # 日志行里有替身与内核给的原文（结果、原因）
            log_label = kit.kernel_text(ui.label("").style("white-space: pre-line")
                                        .classes("dmr-hint dmr-mono dmr-dev-log dmr-kernel-text").mark("dev-log"))

    def update() -> None:
        standin = controller.env_hint == "standin"
        content.set_visibility(standin)
        kpi_box.set_visibility(standin)
        unavailable.set_visibility(not standin)
        if standin and not state["faults_loaded"]:
            state["faults_loaded"] = True
            ui.timer(0.01, refresh_faults, once=True)

    shell.add_updater(update)

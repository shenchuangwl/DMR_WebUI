"""风险中心（v3，只读）：一页看清账户的保证金、敞口、距强平与止损的距离和风控余量。

- 只读：不放任何操作按钮（启动、停止、平仓等都在总览的「统一操作」里）。数据只来自内核现有接口（/state、/positions、
  /positions/external、/alerts）；数值只格式化，派生指标只用 ``riskviews`` 的函数（Decimal），口径写在页面底部的「口径说明」。
- 版面：页头 → 六个指标块（权益、已用保证金、资金利用率、多头名义、空头名义、净敞口）→「风控余量」与「交易限制与运行闸」→
  「敞口分布」（ECharts 横向条形图，旁边一张同样数据的表格）→「持仓风险」表 →「风险相关告警」（只列警告与严重）→「口径说明」。
- 明暗与涨跌色：条形图的多头用涨色、空头用跌色（``theme.updown_colors``，随涨跌色习惯互换）；操作员显式选了深色时按深色
  主题重建，跟随系统时与 K 线一样保持白底板（服务端不知道浏览器明暗）。主题或涨跌色一变整张重建。
- 距强平与距止损的语气（≤ 5% 危险、≤ 15% 警示）只用来着色，仅提示，不是风控规则。

本模块另有总览页共用的局部组件：``HeadroomMeter`` / ``HeadroomList``（风控余量条，语气取状态条的同名状态卡）、``MiniTable``
（小型语义表格）、``StatusList``（带语气的定义列表）、``BoxState``（加载、空、错误三态）、``notes_list``（口径说明）。
报告里建议并入 kit。
"""
from __future__ import annotations

import copy
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import Any

from fastapi.responses import RedirectResponse
from nicegui import ui
from nicegui.elements.mixins.text_element import TextElement

from dmr_console import engineviews as EV
from dmr_console import riskviews as R
from dmr_console import views as V
from dmr_console.app import TITLE, ConsoleUi
from dmr_console.components import kit
from dmr_console.components.gridslot import GridSlot
from dmr_console.components.grids import (DANGER_CELL_CLASS_JS, GET_ROW_CLASS_JS, PNL_CELL_CLASS_JS, RIGHT,
                                          RIGHT_KEEP_CELL_CLASS, alert_grid_options, grid_locale_text, row_class_for)
from dmr_console.components.theme import ECHART_DARK_THEME, updown_colors
from dmr_console.fmt import DASH, fmt_money, fmt_signed_money
from dmr_console.i18n import N_, tr, trn
from dmr_console.pages.oplog import ALERTS_SECTION
from dmr_console.pages.shell import Shell, enter
from dmr_console.state import CHIP_LABELS, StatusBar

PARTS = ("state", "positions", "external", "alerts")
PAGE_TITLE = N_("风险中心")
SUBTITLE = N_("敞口、杠杆、距强平与止损的距离、风控余量（只读）")
# e2e 回归按子串用 get_by_label 定位这些词（W1-B 报告 §7 注意事项 3）：本页与总览的 aria-label 一律不含它们
RESERVED_LABEL_WORDS = ("合约", "口令", "用户名", "名义金额")
HEADROOM_KEYS = ("margin_symbols", "margin_daily_loss", "margin_drawdown", "margin_trades", "margin_model_loss", "risk")
NO_LIMIT_KEYS = ("margin_trades", "margin_model_loss")  # 内核只给余量、不给上限的两项
GATE_KEYS = ("gate", "suppressions", "op_locks", "run_mode", "restrictions", "position_mode", "reconcile")
LIST_TONES = ("ok", "info", "warn", "danger", "unknown")
RISK_NOTES = ("notional", "margin", "unrealized", "distance", "headroom", "tone")
EXPOSURE_SUBTITLE = N_("按合约的多头与空头名义金额（USDT）")
CHART_NAME = N_("多空敞口条形图（同样的数据见旁边的表格）")
# 画布不认 CSS 变量：条形图的文字与网格线照抄令牌（--dmr-text-2、--dmr-border 的浅色 / 深色取值）
CHART_TEXT = {False: "#475467", True: "#a9b3c1"}
CHART_LINE = {False: "#dde3ea", True: "#2a3441"}
CENT = Decimal("0.01")
# 距离格的语气类（JS 常量，只读 riskviews 给的语气码，不拼任何内核数据）
LIQ_TONE_JS = "params => params.data ? 'dmr-rk-dist dmr-rk-dist--' + params.data.liq_tone : ''"
STOP_TONE_JS = "params => params.data ? 'dmr-rk-dist dmr-rk-dist--' + params.data.stop_tone : ''"


def label_safe(text: str) -> bool:
    return not any(word in text for word in RESERVED_LABEL_WORDS)


def _mark(element: ui.element, marker: str | None, suffix: str = "") -> None:
    if marker:
        element.mark(f"{marker}{suffix}")


def _prop(element: ui.element, name: str, value: str | None) -> None:
    """设或删一个属性；与现值相同时不动（定时刷新里每个周期都会调用，避免无谓的推送）。"""
    if value is None:
        if name in element.props:
            element.props.pop(name, None)
    elif element.props.get(name) != value:
        element.props[name] = value


def set_kernel_lang(element: ui.element, kernel: bool) -> None:
    """承载内核原文的元素标 ``lang=zh-CN``（WCAG 3.1.2）；同一元素改显示控制台文字时去掉。"""
    _prop(element, "lang", "zh-CN" if kernel else None)


# ================================================================== 局部组件（总览共用；建议并入 kit）

class HeadroomMeter(kit.Meter):
    """kit 余量条的变体：语气由调用方给（取状态条同名状态卡的语气），不按比例阈值另判；没有上限（比例）时不画条，也不当
    meter（没有可读的当前值），只读文字。另加语气图标（排在标签前）与一行说明（已用比例，或「内核未给出上限」）。
    名字含 e2e 保留词时（例如「合约数余量」）不设角色与 aria-label，标签与取值照常作为文字读出。"""

    def __init__(self, label: str, *, marker: str | None = None) -> None:
        self._label_text = label
        self._width = ""
        super().__init__(label, marker=marker)
        head = self.label.parent_slot.parent
        with head:
            self.icon = ui.icon(kit.TONE_ICONS["unknown"]).classes("dmr-hr__icon")
        self.icon.move(target_container=head, target_index=0)
        with self.root:
            self.meta = ui.label("").classes("dmr-hr__meta dmr-num")
        self.meta.set_visibility(False)
        self.root.classes(add="dmr-hr")
        _mark(self.meta, marker, "-meta")
        self._semantics(False)

    def set(self, used: Any, limit: Any, *, text: str | None = None, tone: str | None = None) -> None:  # noqa: A003
        """同 kit：按「已用 / 上限」画条、写数值文字；``tone`` 给了就用它，不再按比例阈值判语气。"""
        ratio = kit.meter_ratio(used, limit)
        new = (kit.tone_of(tone, LIST_TONES, "unknown") if tone is not None
               else kit.meter_tone(ratio, warn_at=self._warn_at, danger_at=self._danger_at))
        if new != self._tone:
            self.root.classes(remove=f"dmr-meter--{self._tone}", add=f"dmr-meter--{new}")
            self._tone = new
        percent = None if ratio is None else int((ratio * 100).to_integral_value())
        width = f"width: {0 if percent is None else percent}%"
        if width != self._width:
            self.fill.style(width)
            self._width = width
        self.value.set_text(text if text is not None else DASH)
        _prop(self.root, "aria-valuenow", None if percent is None else str(percent))
        _prop(self.root, "aria-valuetext", text or None)

    def show(self, item: Mapping[str, Any], meta: str = "") -> None:
        fill = item.get("fill")
        self.set(fill, 1 if fill is not None else None, text=item.get("text") or DASH, tone=item.get("tone"))
        self.icon.set_name(kit.TONE_ICONS.get(self._tone, kit.TONE_ICONS["unknown"]))
        self.track.set_visibility(fill is not None)
        self._semantics(fill is not None)
        self.meta.set_text(meta)
        self.meta.set_visibility(bool(meta))

    def _semantics(self, bar: bool) -> None:
        if bar and label_safe(self._label_text):
            for name, value in (("role", "meter"), ("aria-label", self._label_text), ("aria-valuemin", "0"), ("aria-valuemax", "100")):
                _prop(self.root, name, value)
        else:
            for name in ("role", "aria-label", "aria-valuemin", "aria-valuemax", "aria-valuenow", "aria-valuetext"):
                _prop(self.root, name, None)


def headroom_meta(item: Mapping[str, Any]) -> str:
    """余量条下面一行：有上限的写已用比例；内核只给余量的两项写明没有上限；风控状态与未知项不写。"""
    if item.get("ratio") is not None:
        return tr("已用 {ratio}").format(ratio=item.get("ratio_text", DASH))
    if item.get("key") in NO_LIMIT_KEYS and item.get("tone") != "unknown":
        return tr("内核未给出上限，不计算已用比例")
    return ""


class HeadroomList:
    """风控余量：六项（顺序同状态条：合约数、日亏损、回撤、开仓次数、模型日亏损余量、风控状态），文字与语气取状态条的同名
    状态卡（``riskviews.headroom_meters``）。状态还没取到时显示骨架。"""

    def __init__(self, *, marker: str) -> None:
        with ui.element("div").classes("dmr-hr-list") as self.root:
            self.loading = kit.skeleton(lines=5, marker=f"{marker}-loading")
            with ui.element("div").classes("dmr-hr-items") as self.items:
                self.meters = {key: HeadroomMeter(tr(CHIP_LABELS[key]), marker=f"{marker}-{key}") for key in HEADROOM_KEYS}
        self.items.set_visibility(False)
        _mark(self.root, marker)

    def update(self, state: Any, *, loaded: bool) -> list[dict]:
        self.loading.set_visibility(not loaded)
        self.items.set_visibility(loaded)
        if not loaded:
            return []
        items = R.headroom_meters(state)
        for item in items:
            meter = self.meters.get(item["key"])
            if meter is not None:
                meter.show(item, headroom_meta(item))
        return items


Cell = Callable[[Mapping[str, Any]], None]


class MiniTable:
    """小型语义表格（table / thead / tbody，表头 th scope=col）：``columns`` 是 (键, 表头, 对齐 left|right)；``set_rows``
    整体重建表体。普通单元格写文字；``cells`` 里给了回调的列由回调在单元格里搭元素（标签、两行文字……）。
    行的标记是 ``<marker>-row``，单元格是 ``<marker>-<键>``，表头是 ``<marker>-th-<键>``。"""

    def __init__(self, columns: Sequence[tuple[str, str, str]], *, marker: str, cells: Mapping[str, Cell] | None = None,
                 caption: str | None = None) -> None:
        self._columns = list(columns)
        self._cells = dict(cells or {})
        self._marker = marker
        with ui.element("div").classes("dmr-mt-wrap") as self.root:
            with ui.element("table").classes("dmr-mt") as self.table:
                if caption:
                    TextElement(tag="caption", text=caption).classes("dmr-sr-only")
                with ui.element("thead"):
                    with ui.element("tr"):
                        for key, header, align in self._columns:
                            th = TextElement(tag="th", text=header).classes(f"dmr-mt__th dmr-mt--{align}")
                            th.props["scope"] = "col"
                            _mark(th, marker, f"-th-{key}")
                self.body = ui.element("tbody")
        _mark(self.root, marker)

    def set_rows(self, rows: Sequence[Mapping[str, Any]]) -> None:
        self.body.clear()
        with self.body:
            for row in rows:
                with ui.element("tr").classes(str(row.get("_class") or "")) as line:
                    for key, _, align in self._columns:
                        build = self._cells.get(key)
                        if build is None:
                            cell = TextElement(tag="td", text=str(row.get(key, DASH))).classes(f"dmr-mt__td dmr-mt--{align}")
                        else:
                            with ui.element("td").classes(f"dmr-mt__td dmr-mt--{align}") as cell:
                                build(row)
                        _mark(cell, self._marker, f"-{key}")
                _mark(line, self._marker, "-row")


class StatusList:
    """带语气的定义列表（dl）：每项 = 语气图标 + 名称（dt）与取值（dd，另有一行细节）。取值、语气与细节取状态条的同名状态卡。"""

    def __init__(self, keys: Sequence[str], *, marker: str) -> None:
        self._rows: dict[str, tuple[ui.element, ui.icon, TextElement, TextElement]] = {}
        self._tones: dict[str, str] = {}
        with ui.element("dl").classes("dmr-sl") as self.root:
            for key in keys:
                with ui.element("div").classes("dmr-sl__item dmr-sl__item--unknown") as item:
                    with ui.element("dt").classes("dmr-sl__term"):
                        icon = ui.icon(kit.TONE_ICONS["unknown"]).classes("dmr-sl__icon")
                        TextElement(tag="span", text=tr(CHIP_LABELS[key])).classes("dmr-sl__name")
                    with ui.element("dd").classes("dmr-sl__desc"):
                        value = TextElement(tag="span", text=DASH).classes("dmr-sl__value")
                        detail = TextElement(tag="span", text="").classes("dmr-sl__detail")
                        detail.set_visibility(False)
                _mark(item, marker, f"-{key}")
                _mark(value, marker, f"-{key}-value")
                _mark(detail, marker, f"-{key}-detail")
                self._rows[key] = (item, icon, value, detail)
                self._tones[key] = "unknown"
        _mark(self.root, marker)

    def update(self, bar: StatusBar) -> None:
        for key, (item, icon, value, detail) in self._rows.items():
            try:
                chip = bar.chip(key)
            except KeyError:
                continue
            tone = chip.tone if chip.tone in LIST_TONES else "unknown"
            if tone != self._tones[key]:
                item.classes(remove=f"dmr-sl__item--{self._tones[key]}", add=f"dmr-sl__item--{tone}")
                self._tones[key] = tone
            icon.set_name(kit.TONE_ICONS.get(tone, kit.TONE_ICONS["unknown"]))
            value.set_text(chip.text)
            detail.set_text(chip.detail)
            detail.set_visibility(bool(chip.detail))


class BoxState:
    """面板正文的加载、空与错误三态：骨架、空态（说明为什么空）、错误（内核原因原样，标 lang=zh-CN）。内容由调用方另放。"""

    def __init__(self, *, marker: str, lines: int = 4) -> None:
        with ui.element("div").classes("dmr-box-state") as self.root:
            self.loading = kit.skeleton(lines=lines, marker=f"{marker}-loading")
            self.empty = kit.empty_state("", icon="o_inbox", compact=True, marker=f"{marker}-empty")
        self.empty.root.set_visibility(False)
        self.which = "loading"

    def show(self, which: str, title: str = "", description: str = "", *, kernel: bool = False) -> None:
        """``which``：loading / empty / error / none（不显示，内容自己显示）。"""
        self.which = which
        self.root.set_visibility(which != "none")
        self.loading.set_visibility(which == "loading")
        self.empty.root.set_visibility(which in ("empty", "error"))
        if which in ("empty", "error"):
            self.empty.set(title, description)
            self.empty.icon.set_name("o_error_outline" if which == "error" else "o_inbox")
            set_kernel_lang(self.empty.description, kernel)


def notes_list(notes: Sequence[tuple[str, str]], *, marker: str) -> ui.element:
    """「口径说明」：一条一个列表项。"""
    with ui.element("ul").classes("dmr-notes") as root:
        for key, text in notes:
            TextElement(tag="li", text=text).classes("dmr-notes__item").mark(f"{marker}-{key}")
    _mark(root, marker)
    return root


def side_cell(row: Mapping[str, Any]) -> None:
    """方向：多 / 空各一个小标签，颜色随涨跌色习惯（多用涨色、空用跌色）。"""
    code = {"LONG": "long", "SHORT": "short"}.get(str(row.get("side_code")), "none")
    TextElement(tag="span", text=str(row.get("side", DASH))).classes(f"dmr-side dmr-side--{code}")


def kernel_alert_grid_options(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """告警表（``grids.alert_grid_options``，列与顺序不变）：「内容」一列是内核原文，标 ``dmr-kernel-text``，截断时悬停看全文。"""
    options = alert_grid_options(rows)
    options["columnDefs"] = [{**c, "cellClass": "dmr-kernel-text", "tooltipField": "message"} if c.get("field") == "message" else c
                             for c in options["columnDefs"]]
    return options


def part_status(controller: Any, parts: Sequence[str]) -> tuple[str, str]:
    """几部分数据合起来的状态：('ready' | 'loading' | 'error', 内核给的错误原因)。拉到过就算就绪（失联时保留旧数据）。"""
    if all(controller.loaded(p) for p in parts):
        return "ready", ""
    errors = [str(controller.errors[p]) for p in parts if p in controller.errors and not controller.loaded(p)]
    if errors:
        return "error", tr("；").join(errors)
    return "loading", ""


# ================================================================== 敞口图

def exposure_option(exp: R.Exposure, *, updown: str, dark: bool | None) -> dict:
    """敞口分布的 ECharts 选项：横向条形图，每个合约两根条（多头用涨色、空头用跌色），条尾写金额（与表格同一格式）。
    不含任何 JS；提示框用 richText（画在画布里，不渲染 HTML）。数值换成浮点只用于画图，文字一律来自 fmt。"""
    up, down = updown_colors(updown, dark)
    explicit_dark = dark is True
    text, line = CHART_TEXT[explicit_dark], CHART_LINE[explicit_dark]

    def series(name: str, values: list[Decimal], color: str) -> dict:
        return {
            "name": name, "type": "bar", "barMaxWidth": 14, "barGap": "30%", "barCategoryGap": "38%",
            "itemStyle": {"color": color, "borderRadius": [0, 3, 3, 0]},
            "label": {"show": True, "position": "right", "color": text, "fontSize": 11},
            "data": [{"value": float(v.quantize(CENT)), "label": {"show": v > 0, "formatter": fmt_money(v)}} for v in values],
        }

    rows = exp.by_symbol
    return {
        "animation": False,
        "aria": {"enabled": False},  # 名字由容器给（role=img + aria-label），同样的数据在旁边的表格里
        "grid": {"left": 4, "right": 72, "top": 30, "bottom": 2, "containLabel": True},
        "legend": {"top": 0, "left": 0, "itemWidth": 12, "itemHeight": 8, "textStyle": {"color": text, "fontSize": 12}},
        "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}, "renderMode": "richText"},
        "xAxis": {"type": "value", "axisLabel": {"color": text, "fontSize": 11, "hideOverlap": True}, "splitLine": {"lineStyle": {"color": line}},
                  "axisLine": {"show": False}},
        "yAxis": {"type": "category", "inverse": True, "data": [r.symbol for r in rows], "axisTick": {"show": False},
                  "axisLabel": {"color": text, "fontSize": 12}, "axisLine": {"lineStyle": {"color": line}}},
        "series": [series(tr("多头"), [r.long for r in rows], up), series(tr("空头"), [r.short for r in rows], down)],
    }


def chart_height(exp: R.Exposure) -> int:
    return max(168, 44 + 40 * len(exp.by_symbol))


def chart_look(dark: bool | None) -> tuple[dict | None, str]:
    """与 K 线同一约定（P-10）：显式深色 → 深色主题 + 表面色底板；显式浅色 → 默认主题 + 表面色底板；跟随系统 → 白底板。"""
    return (copy.deepcopy(ECHART_DARK_THEME) if dark is True else None,
            "w-full dmr-chart-surface dmr-rk-chart" + ("" if dark is None else " dmr-chart-themed"))


# ================================================================== 持仓风险表

RISK_COLUMNS = [
    # 列宽合计 1140（止损价列再按 flex 补满）：1440 宽时整表放下，更窄时在面板内横向滚动；英文的「System protection」
    # 「Unassigned」也不截断。止损价是内核原文（可能很长），截断时悬停看全文
    {"field": "symbol", "headerName": N_("合约"), "width": 112, "pinned": "left"},
    {"field": "side", "headerName": N_("方向"), "width": 80},
    {"field": "notional", "headerName": N_("名义金额"), "width": 92, **RIGHT},
    {"field": "mark", "headerName": N_("标记价"), "width": 92, **RIGHT},
    {"field": "liquidation", "headerName": N_("强平价"), "width": 92, **RIGHT},
    {"field": "liq_distance", "headerName": N_("距强平"), "width": 80, ":cellClass": LIQ_TONE_JS, **RIGHT_KEEP_CELL_CLASS},
    {"field": "stop", "headerName": N_("止损价"), "width": 120, "flex": 1, "minWidth": 120, "tooltipField": "stop",
     "cellClass": "dmr-kernel-text"},
    {"field": "stop_distance", "headerName": N_("距止损"), "width": 76, ":cellClass": STOP_TONE_JS, **RIGHT_KEEP_CELL_CLASS},
    {"field": "pnl", "headerName": N_("未实现盈亏"), "width": 92, ":cellClass": PNL_CELL_CLASS_JS, **RIGHT_KEEP_CELL_CLASS},
    {"field": "protection", "headerName": N_("保护"), "width": 132, ":cellClass": DANGER_CELL_CLASS_JS},
    {"field": "leverage", "headerName": N_("杠杆"), "width": 80},
    {"field": "ownership", "headerName": N_("归属"), "width": 92},
]


def risk_grid_options(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """持仓风险表（AG Grid）：行来自 ``riskviews.position_risk_rows``（距强平从近到远）；距离格按语气着色，仅提示。
    表头可换行（英文较长）；单元格一律按文本渲染。"""
    return {
        "columnDefs": [{**c, "headerName": tr(c["headerName"])} for c in RISK_COLUMNS],
        "rowData": [{**row, "row_class": row_class_for(dict(row))} for row in rows],
        "defaultColDef": {"sortable": True, "resizable": True, "wrapHeaderText": True, "autoHeaderHeight": True},
        "domLayout": "autoHeight",
        "suppressFieldDotNotation": True,
        "enableCellTextSelection": True,
        "animateRows": False,
        "tooltipShowDelay": 300,
        ":getRowClass": GET_ROW_CLASS_JS,
        "localeText": grid_locale_text(),
    }


# ================================================================== 页面

def register(console: ConsoleUi) -> None:
    @ui.page("/risk", title=f"风险中心 · {TITLE}")
    def risk_page():
        shell = enter(console, page="risk", parts=PARTS)
        if isinstance(shell, RedirectResponse):
            return shell
        build(shell)
        shell.start()


def account_subs(state: Any) -> tuple[str, str, str]:
    """（权益, 可用保证金, 已用保证金）三个指标块的副值：单位与来源（钱包余额、已用保证金）。没有数时为空。"""
    equity, available = R.account(state)
    account = state.get("account") if isinstance(state, Mapping) else None
    wallet = account.get("wallet") if isinstance(account, Mapping) else None
    used = R.margin_used(state)
    return (tr("USDT · 钱包余额 {wallet}").format(wallet=fmt_money(wallet)) if equity is not None else "",
            tr("USDT · 已用 {used}").format(used=fmt_money(used)) if used is not None else
            ("USDT" if available is not None else ""),
            tr("USDT · 权益 − 可用保证金") if used is not None else "")


def build(shell: Shell) -> None:
    if EV.is_engine(shell.controller.state, shell.controller.env_hint):  # 引擎模式另一套版面（§6.4 /risk）
        build_engine(shell)
        return
    controller = shell.controller
    tz = shell.console.tz
    shell.page_header(tr(PAGE_TITLE), tr(SUBTITLE), icon="o_shield")
    rendered: dict[str, Any] = {"positions": None, "alerts": -1, "chart": None, "look": None, "grid": None}

    with shell.body:
        with kit.kpi_grid(marker="rk-kpis").classes("dmr-rk-kpis"):
            equity = kit.kpi_tile(tr("权益"), icon="o_account_balance", marker="rk-kpi-equity")
            used = kit.kpi_tile(tr("已用保证金"), icon="o_lock", marker="rk-kpi-used")
            usage = kit.kpi_tile(tr("资金利用率"), icon="o_data_usage", marker="rk-kpi-usage")
            long_ = kit.kpi_tile(tr("多头名义"), icon="o_north_east", marker="rk-kpi-long")
            short = kit.kpi_tile(tr("空头名义"), icon="o_south_east", marker="rk-kpi-short")
            net = kit.kpi_tile(tr("净敞口"), icon="o_balance", marker="rk-kpi-net")

        with ui.element("div").classes("dmr-rk-split"):
            with kit.panel(tr("风控余量"), subtitle=tr("文字、语气与阈值同状态条；条长为已用比例"), icon="o_speed",
                           marker="rk-panel-headroom"):
                headroom = HeadroomList(marker="rk-headroom")
            with kit.panel(tr("交易限制与运行闸"), subtitle=tr("内核当前是否放行新开仓"), icon="o_traffic",
                           marker="rk-panel-gate"):
                gate_loading = kit.skeleton(lines=5, marker="rk-gate-loading")
                gates = StatusList(GATE_KEYS, marker="rk-gate")
                gates.root.set_visibility(False)

        with kit.panel(tr("敞口分布"), subtitle=tr(EXPOSURE_SUBTITLE), icon="o_stacked_bar_chart",
                       marker="rk-panel-exposure") as exposure_panel:
            exposure_state = BoxState(marker="rk-exposure")
            with ui.element("div").classes("dmr-rk-exposure") as exposure_content:
                chart_holder = ui.element("div").classes("dmr-rk-chart-box")
                exposure_table = MiniTable([("symbol", tr("合约"), "left"), ("long", tr("多头"), "right"),
                                            ("short", tr("空头"), "right"), ("net", tr("净敞口"), "right"),
                                            ("gross", tr("总敞口"), "right")],
                                           marker="rk-exposure-table", caption=tr("敞口分布（USDT）"))
                exposure_table.root.classes(add="dmr-mt-wrap--boxed")
            exposure_content.set_visibility(False)

        with kit.panel(tr("持仓风险"), subtitle=tr("按距强平从近到远；距离的颜色仅提示"), icon="o_warning_amber",
                       marker="rk-panel-positions", flush=True) as risk_panel:
            risk_panel.root.classes(add="dmr-grid-panel")
            risk_state = BoxState(marker="rk-risk")
            risk_state.root.classes(add="dmr-box-pad")
            risk_grid_holder = ui.element("div").classes("w-full")

        with kit.panel(tr("风险相关告警"), subtitle=tr("只列警告与严重级别"), icon="o_notifications_active",
                       marker="rk-panel-alerts", flush=True) as alerts_panel:
            alerts_panel.root.classes(add="dmr-grid-panel")
            with alerts_panel.actions:
                ui.link(tr("查看全部告警"), f"/oplog?section={ALERTS_SECTION}").classes("dmr-more-link").mark("rk-alerts-link")
            alerts = GridSlot("rk-alerts-grid", "rk-alerts-empty", kernel_alert_grid_options, empty_text=N_("（暂无警告或严重告警）"))

        with kit.panel(tr("口径说明"), icon="o_info", marker="rk-panel-method"):
            notes_list(R.method_notes(*RISK_NOTES), marker="rk-method")

    def draw_chart(exp: R.Exposure) -> None:
        """敞口图：主题或涨跌色变了（或第一次）整张重建；只有数据变了就地换选项。"""
        option = exposure_option(exp, updown=shell.updown, dark=shell.theme)
        look = (shell.theme, shell.updown)
        chart = rendered["chart"]
        if chart is None or rendered["look"] != look:
            chart_holder.clear()
            with chart_holder:
                theme, classes = chart_look(shell.theme)
                chart = ui.echart(option, theme=theme).classes(classes).mark("rk-exposure-chart")
            chart.props["role"] = "img"
            chart.props["aria-label"] = tr(CHART_NAME)
            rendered["chart"], rendered["look"] = chart, look
        else:
            chart.options.clear()
            chart.options.update(option)
            chart.update()
        chart.style(f"height: {chart_height(exp)}px")

    def show_grid(rows: list[dict]) -> None:
        grid = rendered["grid"]
        if grid is None:
            risk_grid_holder.clear()
            with risk_grid_holder:
                grid = ui.aggrid(risk_grid_options(rows), auto_size_columns=False).classes("dmr-rk-grid").mark("rk-risk-grid")
            rendered["grid"] = grid
        else:
            grid.options["rowData"] = risk_grid_options(rows)["rowData"]
            grid.update()

    def drop_grid() -> None:
        if rendered["grid"] is not None:
            risk_grid_holder.clear()
            rendered["grid"] = None

    def update_positions() -> None:
        status, reason = part_status(controller, ("positions", "external"))
        key = (status, controller.versions["positions"], controller.versions["external"], reason)
        if rendered["positions"] == key:
            return
        rendered["positions"] = key
        exp = R.exposure(controller.positions, controller.external)
        ready = status == "ready"
        long_.set_value(fmt_money(exp.long) if ready else DASH, sub="USDT" if ready else "")
        short.set_value(fmt_money(exp.short) if ready else DASH, sub="USDT" if ready else "")
        net.set_value(fmt_signed_money(exp.net) if ready else DASH,
                      sub=tr("USDT · 总敞口 {gross}").format(gross=fmt_money(exp.gross)) if ready else "")
        skipped = trn("{n} 个持仓算不出名义金额，未计入", exp.skipped).format(n=exp.skipped) if ready and exp.skipped else ""
        net.set_hint(skipped)
        exposure_panel.set_subtitle(tr(EXPOSURE_SUBTITLE) + (tr("；") + skipped if skipped else ""))
        rows = R.position_risk_rows(controller.positions, controller.external) if ready else []
        if status == "error":
            exposure_state.show("error", tr("持仓暂时读不到"), reason, kernel=True)
            risk_state.show("error", tr("持仓暂时读不到"), reason, kernel=True)
        elif status == "loading":
            exposure_state.show("loading")
            risk_state.show("loading")
        elif not rows:
            exposure_state.show("empty", tr("当前没有持仓"), tr("登记持仓、待确认与外部持仓都为空，没有敞口。"))
            risk_state.show("empty", tr("当前没有持仓"), tr("登记持仓、待确认与外部持仓都为空，没有敞口。"))
        else:
            if exp.by_symbol:
                exposure_state.show("none")
            else:
                exposure_state.show("empty", tr("没有可计入的敞口"), skipped)
            risk_state.show("none")
        exposure_content.set_visibility(ready and bool(exp.by_symbol))
        if ready and exp.by_symbol:
            exposure_table.set_rows(R.exposure_rows(exp))
            draw_chart(exp)
        if ready and rows:
            show_grid(rows)
        else:
            drop_grid()

    def update() -> None:
        state = controller.state
        loaded_state = controller.loaded("state")
        eq, _ = R.account(state)
        equity_sub, _, used_sub = account_subs(state)
        equity.set_value(fmt_money(eq) if eq is not None else DASH, sub=equity_sub)
        margin = R.margin_used(state)
        used.set_value(fmt_money(margin) if margin is not None else DASH, sub=used_sub)
        usage.set_value(R.fmt_ratio(R.margin_usage(state)), sub=tr("已用保证金 ÷ 权益"))
        headroom.update(state, loaded=loaded_state)
        gate_loading.set_visibility(not loaded_state)
        gates.root.set_visibility(loaded_state)
        if loaded_state:
            gates.update(controller.status_bar())
        update_positions()
        if rendered["alerts"] != controller.versions["alerts"]:
            rendered["alerts"] = controller.versions["alerts"]
            alerts.show(V.alert_rows(R.risk_alerts(controller.alerts), tz=tz), loaded=controller.loaded("alerts"))

    def redraw() -> None:
        rendered["look"] = None  # 下一次画图整张重建
        rendered["positions"] = None

    shell.on_theme_change(redraw)
    shell.on_updown_change(redraw)
    shell.add_updater(update)
    update()


# ------------------------------------------------------------------ 引擎模式（P4，接口约定 §6.4 /risk）

ENGINE_SUBTITLE = N_("账户、总杠杆、名额与引擎自检（只读）")
ENGINE_BLOCK_ICONS = {"account": "o_account_balance", "leverage": "o_speed", "slots": "o_event_seat", "selfcheck": "o_fact_check",
                      # 第二阶段 C-4 追加的四块（渲染循环不变，按块通用渲染）
                      "margin": "o_account_balance_wallet", "holds": "o_pause_circle", "exchange": "o_sync_alt",
                      "account_config": "o_manage_accounts"}


def build_engine(shell: Shell) -> None:
    """引擎模式的风险中心：四块（账户、总杠杆、名额、引擎自检），视图由 ``EV.risk_blocks`` 生成；原来的日亏损、回撤、
    模型级限额几块不显示，底部写一句原因。自检还没做完时自检一块只写一句，不逐项列。"""
    controller = shell.controller
    tz = shell.console.tz
    rendered = {"state": None}
    shell.page_header(tr(PAGE_TITLE), tr(ENGINE_SUBTITLE), icon="o_shield")
    with shell.body:
        blocks_box = ui.element("div").classes("dmr-eng-blocks").mark("rk-engine-blocks")
        ui.label(tr(EV.RISK_FOOTER)).classes("dmr-eng-note").mark("rk-engine-footer")

    def draw() -> None:
        blocks_box.clear()
        with blocks_box:
            for block in EV.risk_blocks(controller.state, tz=tz):
                with kit.panel(block.title, icon=ENGINE_BLOCK_ICONS.get(block.key), marker=f"rk-engine-{block.key}"):
                    for index, row in enumerate(block.rows):
                        with ui.element("div").classes("dmr-eng-kv").mark(f"rk-engine-{block.key}-row-{index}"):
                            ui.label(row.label).classes("dmr-eng-kv__label")
                            ui.label(row.text).classes(f"dmr-eng-kv__value dmr-eng-tone--{row.tone}").mark(
                                f"rk-engine-{block.key}-value-{index}")
                    if block.note:
                        kit.kernel_text(ui.label(block.note).classes("dmr-eng-note").mark(f"rk-engine-{block.key}-note"))

    def update() -> None:
        key = (controller.versions["state"], controller.loaded("state"))
        if rendered["state"] != key:
            rendered["state"] = key
            draw()

    shell.add_updater(update)
    update()

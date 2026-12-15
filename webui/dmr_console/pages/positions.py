"""持仓页：按归属分组（策略仓、混合仓、接管仓、AI 仓、其他），待确认与外部（已忽略）的仓单列。

每组一张表；没有仓的组只显示一行「（无）」。数据没取到之前显示「加载中…」，取到之后才显示真实的空。
托管中的持仓每行有「部分平仓」「平掉此仓」；待确认仓有「接管」「忽略」（来源待核对的还有「恢复托管」），
接管仓与混合仓有「取消托管」，外部保护的接管仓有「交给系统管理止损」。置灰只是提示，是否允许以内核为准。

v3 版面（W2-G3）：页头（标题、新鲜度、刷新）→ 六个指标块 → 分区跳转（托管、无保护、接管、外部与待确认、挂单）→ 两个操作
面板（持仓操作、待确认与接管仓操作）→ 各分区的面板（全部可见，不用页签隐藏）→ 口径说明。

- 指标块只做格式化与加总：名义敞口与未实现盈亏合计用 ``riskviews``（Decimal），计数取自本页持仓表（与表格同一份数据）。
- 「无保护持仓」面板列出登记仓（接管中、托管中、平仓中）里没有任何保护的行（与各组表里标红的行相同），没有时明说。
- 「挂单」面板是内核 ``GET /orders`` 里的交易所挂单快照（普通挂单与条件单），只在本页在线时由本页定时拉取；传输失败或
  内核回错误时保留上一次的数据，错误写在面板里（链路失联仍由外壳的统一拉取判定）。
- 行内操作的按钮、启用规则、弹窗与请求一律不变；元素换进面板，文字与标记不变。
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fastapi.responses import RedirectResponse
from nicegui import ui
from nicegui.elements.mixins.text_element import TextElement

from dmr_console import engineviews as EV
from dmr_console import labels as L
from dmr_console import operations as O
from dmr_console import riskviews as R
from dmr_console.app import TITLE, ConsoleUi
from dmr_console.client import KernelError, KernelUnreachable
from dmr_console.components import kit
from dmr_console.components.gridslot import GridSlot
from dmr_console.components.grids import HEADER_WRAP, RIGHT, grid_locale_text, locale_widths, position_grid_options
from dmr_console.components.opdialogs import OpDialogs
from dmr_console.components.theme import DANGER_ICON, with_icon
from dmr_console.fmt import DASH, fmt_money, fmt_number, fmt_signed_money, fmt_time, sign_of
from dmr_console.i18n import N_, tr, trn
from dmr_console.pages.shell import Shell, enter
from dmr_console.state import position_action_states, row_action_states
from dmr_console.views import GROUP_HINTS, GROUP_TITLES, PositionGroup

log = logging.getLogger(__name__)

PARTS = ("state", "positions", "external")
PAGE_TITLE = N_("持仓")
SUBTITLE = N_("按归属分组的全部持仓与交易所挂单；行内操作是否可用以内核判定为准")
TAKEOVER_HINT = N_("接管、忽略、恢复托管、取消托管、交给系统管理止损；置灰时旁边写明原因，最终由内核判定。")
COUNT_TITLE = N_("{title}（{count}）")  # 组标题带条数（中文与 v2 逐字相同）

REGISTERED_GROUPS = ("strategy", "mixed", "takeover", "ai", "other")  # 登记仓（接管中、托管中、平仓中）所在的组
# 分区（页面先后 = 跳转标签先后）：(键, 标签源文, 分区里的组)。「托管」是系统按归属托管的四组；「无保护」与「挂单」是单独的面板。
SECTIONS = (("managed", N_("托管"), ("strategy", "mixed", "ai", "other")), ("unprotected", N_("无保护"), ()),
            ("takeover", N_("接管"), ("takeover",)), ("external", N_("外部与待确认"), ("pending", "external")),
            ("orders", N_("挂单"), ()))
SECTION_NAV_LABEL = N_("页内分区")
# 指标块：(键, 标签源文, 图标, 主值单位)。单位写在主值后面（与顶栏「权益 1,008.64 USDT」同一写法），标签保持一行
KPI_TILES = (("count", N_("持仓数"), "o_layers", None), ("long", N_("多头名义"), "o_trending_up", "USDT"),
             ("short", N_("空头名义"), "o_trending_down", "USDT"), ("upnl", N_("未实现盈亏合计"), "o_show_chart", "USDT"),
             ("unprotected", N_("无保护"), "o_gpp_maybe", None), ("pending", N_("待确认与外部"), "o_pending_actions", None))
METHOD_NOTES = (
    N_("名义金额 = |数量| × 标记价；没有有效标记价时改用开仓均价。多头、空头分别加总，含登记、待确认与外部持仓；"
       "缺少价格的持仓不计入并在指标块上注明。"),
    N_("净敞口 = 多头名义 − 空头名义；总敞口 = 多头名义 + 空头名义。"),
    N_("未实现盈亏合计 = 各持仓内核给出的未实现盈亏之和（按十进制计算，不经浮点），只格式化，不另算。"),
    N_("持仓数、无保护与待确认的计数取自本页的持仓表；无保护只统计登记仓（接管中、托管中、平仓中）。"),
    N_("挂单是内核的交易所挂单快照（普通挂单与条件单），快照时间写在挂单面板的标题旁。"),
)

# ------------------------------------------------------------------ 挂单（纯函数，不碰 NiceGUI）

ORDER_KIND_LABELS = {"algo": N_("条件单"), "open": N_("普通挂单")}
ORDER_SIDE_LABELS = {"BUY": N_("买入"), "SELL": N_("卖出")}
WORKING_TYPE_LABELS = {"CONTRACT_PRICE": N_("最新价"), "MARK_PRICE": N_("标记价")}
CLOSE_POSITION = N_("全部平仓")  # 条件单「平掉整个仓」时内核不给数量
ORDER_FLAG_CLOSE = N_("平仓")
ORDER_FLAG_REDUCE = N_("只减仓")
# 挂单表的列（只在本页用）：表头源文在使用处翻译；单元格一律按文本渲染，没有任何 JS 键
ORDER_COLUMNS = (
    {"field": "symbol", "headerName": N_("合约"), "width": 120, "pinned": "left"},
    {"field": "position_side", "headerName": N_("持仓方向"), "width": 96},
    {"field": "side", "headerName": N_("买卖"), "width": 72},
    {"field": "kind", "headerName": N_("类别"), "width": 96},
    {"field": "type", "headerName": N_("类型"), "width": 168},
    {"field": "qty", "headerName": N_("数量"), "width": 104, "tooltipField": "qty", **RIGHT},
    {"field": "filled", "headerName": N_("已成交"), "width": 96, **RIGHT},
    {"field": "trigger", "headerName": N_("触发价"), "width": 112, "tooltipField": "trigger", **RIGHT},
    {"field": "working", "headerName": N_("触发依据"), "width": 96},
    {"field": "flags", "headerName": N_("平仓属性"), "width": 104, "tooltipField": "flags"},
    {"field": "status", "headerName": N_("状态"), "width": 88},
    {"field": "order_id", "headerName": N_("订单号"), "width": 144, "cellClass": "dmr-mono", "tooltipField": "order_id"},
    {"field": "updated", "headerName": N_("更新时间"), "width": 168},
)
ORDER_EN_WIDTHS = {"qty": 120, "flags": 176}  # 英文取值更长的列（「Entire position」「Close position, Reduce only」）


def _dicts(items: Any) -> list[Mapping[str, Any]]:
    return [item for item in items if isinstance(item, Mapping)] if isinstance(items, (list, tuple)) else []


def _text(value: Any) -> str:
    return value if isinstance(value, str) and value else DASH


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _code(value: Any) -> str:
    """交易所给的编号：整数（交易所订单号、条件单号）或非空字符串（客户端编号）原样显示，其他写「—」。"""
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return value if isinstance(value, str) and value.strip() else DASH


def order_rows(data: Any, *, tz: Any = None) -> list[dict]:
    """交易所挂单快照（``GET /orders`` 的 ``exchange_algo`` 与 ``exchange_open``）→ 挂单表的行。条件单在前；按合约排序。
    数值只格式化（``fmt_number`` 保留内核的位数），交易所的代码（类型、状态）原样显示；坏数据不抛异常。"""
    snap = data if isinstance(data, Mapping) else {}
    rows: list[dict] = []
    for kind, key, type_key, id_key in (("algo", "exchange_algo", "algo_type", "client_algo_id"),
                                        ("open", "exchange_open", "order_type", "client_order_id")):
        for item in _dicts(snap.get(key)):
            close_position = item.get("close_position") is True
            qty = item.get("qty")
            flags = [tr(ORDER_FLAG_CLOSE)] if close_position else []
            if item.get("reduce_only") is True:
                flags.append(tr(ORDER_FLAG_REDUCE))
            rows.append({
                "kind": tr(ORDER_KIND_LABELS[kind]),
                "kind_code": kind,
                "symbol": _text(item.get("symbol")),
                "position_side": L.label_of(L.SIDE_LABELS, item.get("position_side")) or DASH,
                "side": L.label_of(ORDER_SIDE_LABELS, item.get("side")) or DASH,
                "type": _text(item.get(type_key)),
                "qty": tr(CLOSE_POSITION) if close_position and _blank(qty) else fmt_number(qty),
                "filled": fmt_number(item.get("filled_qty")) if kind == "open" else DASH,
                "trigger": fmt_number(item.get("trigger_price")),
                "working": L.label_of(WORKING_TYPE_LABELS, item.get("working_type")) or DASH,
                "flags": tr("、").join(flags) if flags else DASH,
                "status": _text(item.get("raw_status") if not _blank(item.get("raw_status")) else item.get("status")),
                # 客户端编号为空时用交易所编号（整数）
                "order_id": _code(item.get(id_key)) if _code(item.get(id_key)) != DASH else _code(
                    item.get("algo_id") if kind == "algo" else item.get("exchange_order_id")),
                "updated": fmt_time(item.get("updated_ms"), tz),
            })
    rows.sort(key=lambda r: (r["kind_code"] != "algo", r["symbol"], r["order_id"]))
    return rows


def order_grid_options(rows: Iterable[dict]) -> dict[str, Any]:
    """挂单表的 AG Grid 选项：与其他表相同的外观与 ``localeText``；没有带 ``:`` 的键（不执行任何 JS）。列头放不下时换行；
    英文下按 ``ORDER_EN_WIDTHS`` 放宽。"""
    columns = locale_widths([{**column, "headerName": tr(column["headerName"])} for column in ORDER_COLUMNS], ORDER_EN_WIDTHS)
    return {
        "columnDefs": columns,
        "rowData": list(rows),
        "defaultColDef": {"sortable": True, "resizable": True, **HEADER_WRAP},
        "domLayout": "autoHeight",
        "suppressFieldDotNotation": True,
        "enableCellTextSelection": True,
        "animateRows": False,
        "tooltipShowDelay": 300,
        "localeText": grid_locale_text(),
    }


def snapshot_text(data: Any, *, tz: Any = None) -> str:
    """挂单面板标题旁的说明：快照时间（内核给的 ``snapshot_ms``）。"""
    at = data.get("snapshot_ms") if isinstance(data, Mapping) else None
    if isinstance(at, int) and not isinstance(at, bool):
        return tr("交易所挂单快照 · {time}").format(time=fmt_time(at, tz))
    return tr("交易所挂单快照（普通挂单与条件单）")


# ------------------------------------------------------------------ 指标块与分区计数（纯函数）

def unprotected_rows(groups: Sequence[PositionGroup]) -> list[dict]:
    """登记仓里没有任何保护的行（与各组表里标红的行相同：``danger``），按组的先后。"""
    return [row for group in groups if group.key in REGISTERED_GROUPS for row in group.rows if row.get("danger")]


def section_counts(groups: Sequence[PositionGroup]) -> dict[str, int]:
    """跳转标签上的条数：各分区面板里的行数（挂单另算）。"""
    sizes = {group.key: len(group.rows) for group in groups}
    counts = {key: sum(sizes.get(k, 0) for k in keys) for key, _, keys in SECTIONS if keys}
    counts["unprotected"] = len(unprotected_rows(groups))
    return counts


def position_kpis(registered: Any, external: Any, groups: Sequence[PositionGroup], *, loaded: bool) -> dict[str, dict[str, str]]:
    """六个指标块的文字与语气。数值只格式化与加总（``riskviews``，Decimal）；没取到数据时是「—」加「加载中…」。"""
    if not loaded:
        return {key: {"value": DASH, "sub": tr("加载中…"), "hint": "", "tone": "neutral", "value_tone": "neutral"}
                for key, *_ in KPI_TILES}
    sizes = {group.key: len(group.rows) for group in groups}
    registered_n = sum(sizes.get(k, 0) for k in REGISTERED_GROUPS)
    pending_n, external_n = sizes.get("pending", 0), sizes.get("external", 0)
    unprotected_n = len(unprotected_rows(groups))
    exposure = R.exposure(registered, external)
    skipped = (trn("{n} 个持仓缺少价格，未计入", exposure.skipped).format(n=exposure.skipped) if exposure.skipped else "")
    upnl, counted = R.unrealized_total(registered, external)
    upnl_sign = sign_of(upnl)
    return {
        "count": {"value": str(registered_n + pending_n + external_n), "hint": "", "tone": "neutral", "value_tone": "neutral",
                  "sub": tr("登记 {registered} · 待确认与外部 {other}").format(registered=registered_n, other=pending_n + external_n)},
        "long": {"value": fmt_money(exposure.long), "sub": tr("净敞口 {net}").format(net=fmt_signed_money(exposure.net)),
                 "hint": skipped, "tone": "neutral", "value_tone": "neutral"},
        "short": {"value": fmt_money(exposure.short), "sub": tr("总敞口 {gross}").format(gross=fmt_money(exposure.gross)),
                  "hint": skipped, "tone": "neutral", "value_tone": "neutral"},
        "upnl": {"value": DASH if upnl is None else fmt_signed_money(upnl), "hint": "", "tone": "neutral",
                 "sub": trn("{n} 个持仓计入", counted).format(n=counted),
                 "value_tone": "up" if upnl_sign > 0 else "down" if upnl_sign < 0 else "flat"},
        "unprotected": {"value": str(unprotected_n), "sub": tr("登记仓里没有任何保护"), "hint": "",
                        "tone": "danger" if unprotected_n else "ok", "value_tone": "danger" if unprotected_n else "neutral"},
        "pending": {"value": str(pending_n + external_n), "hint": "", "value_tone": "neutral",
                    "sub": tr("待确认 {pending} · 外部 {external}").format(pending=pending_n, external=external_n),
                    "tone": "warn" if pending_n else "neutral"},
    }


# ------------------------------------------------------------------ 局部组件（建议并入 kit）

def kpi_unit(tile: kit.KpiTile, unit: str) -> TextElement:
    """指标块主值后面的小号单位：把主值挪进一行（主值、单位按基线对齐，放不下时单位折到下一行），单位是一个 span。
    主值元素本身（类名、标记、``set_value``）不变。建议并入 kit：``kpi_tile(..., unit=...)``。"""
    with tile.root:
        row = ui.element("div").classes("dmr-kpi__valrow")
    row.move(target_container=tile.root, target_index=1)  # 紧跟在标签行后面，即主值原来的位置
    tile.value.move(target_container=row)
    with row:
        unit_label = TextElement(tag="span", text=unit).classes("dmr-kpi__unit")
    return unit_label


class SectionNav:
    """页内分区跳转：一个 ``<nav>``（名字 ``label``），每个分区一个指向面板的页内链接（``#元素编号``，浏览器原生跳转并把
    面板滚进视野，不用页面脚本），链接里写分区名与条数（条数可带 danger / warn 语气）。链接先后 = 页面里分区的先后。

    元素建好后才能拿到目标的编号，所以先建空的 ``<nav>`` 占位，分区建好后再 ``add``。点击时可选地回调（例如「告警已读」）。"""

    def __init__(self, *, label: str, marker: str | None = None) -> None:
        self._marker = marker
        self.links: dict[str, ui.link] = {}
        self.counts: dict[str, TextElement] = {}
        self._tones: dict[str, str] = {}
        with ui.element("nav").classes("dmr-secnav") as self.root:
            pass
        self.root.props["aria-label"] = label
        if marker:
            self.root.mark(marker)

    def add(self, key: str, text: str, target: ui.element, *, on_click: Callable[[], Any] | None = None) -> ui.link:
        with self.root:
            with ui.link("", target).classes("dmr-secnav__link") as link:
                TextElement(tag="span", text=text).classes("dmr-secnav__text")
                count = TextElement(tag="span", text="").classes("dmr-secnav__count dmr-num")
                count.set_visibility(False)
        if self._marker:
            link.mark(f"{self._marker}-{key}")
            count.mark(f"{self._marker}-{key}-count")
        if on_click is not None:
            link.on("click", on_click)
        self.links[key], self.counts[key], self._tones[key] = link, count, "neutral"
        return link

    def set_count(self, key: str, text: str | None, tone: str = "neutral") -> None:
        count = self.counts.get(key)
        if count is None:
            return
        count.set_text(text or "")
        count.set_visibility(bool(text))
        tone = kit.tone_of(tone)
        if tone != self._tones[key]:
            count.classes(remove=f"dmr-secnav__count--{self._tones[key]}", add=f"dmr-secnav__count--{tone}")
            self._tones[key] = tone


# ------------------------------------------------------------------ 挂单的拉取（只在本页在线时）

class OrdersFeed:
    """持仓页自己拉的交易所挂单快照（``GET /orders``）。只读；不改控制器的数据与链路状态（失联由外壳的统一拉取判定）。

    - 拉到了：换上新数据，版本号在内容变了时加一，清掉错误。
    - 失联（传输失败）：保留上一次的数据，错误写失联原因；内核回错误：保留数据，错误按内核原因（``error_text``）。
    - 会话失效（401）不在这里处理：外壳的统一拉取同样会收到 401 并送回登录页。"""

    def __init__(self, controller: Any, now_ms: Callable[[], int]) -> None:
        self._controller = controller
        self._now_ms = now_ms
        self.data: Any = None
        self.error = ""
        self.version = 0
        self.fetched_ms: int | None = None
        self._attempt_ms: int | None = None

    @property
    def loaded(self) -> bool:
        return self.fetched_ms is not None

    async def refresh(self) -> None:
        controller = self._controller
        if controller.closed or controller.session_invalid:
            return
        self._attempt_ms = self._now_ms()
        try:
            data = await controller.api.orders(controller.session.token)
        except KernelUnreachable as exc:
            self.error = exc.reason
        except KernelError as exc:
            self.error = O.error_text(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - 一个面板拉取出错不能拖垮整页
            log.exception("读取挂单时出现未预期的错误")
            self.error = tr("内部错误（{name}）").format(name=type(exc).__name__)
        else:
            first = self.fetched_ms is None
            self.fetched_ms = self._now_ms()
            self.error = ""
            if first or data != self.data:
                self.data = data
                self.version += 1

    async def refresh_if_due(self, *, max_age_s: float) -> bool:
        if self._attempt_ms is not None and self._now_ms() - self._attempt_ms < max_age_s * 1000:
            return False
        await self.refresh()
        return True


# ------------------------------------------------------------------ 页面

@dataclass
class _GroupView:
    title: TextElement
    slot: GridSlot
    panel: kit.Panel


def register(console: ConsoleUi) -> None:
    @ui.page("/positions", title=f"持仓 · {TITLE}")
    def positions_page():
        shell = enter(console, page="positions", parts=PARTS)
        if isinstance(shell, RedirectResponse):
            return shell
        build(shell)
        shell.start()


def _grid_panel(title: str, *, subtitle: str | None = None, marker: str, icon: str | None = None) -> kit.Panel:
    """放整张表格的面板（正文不留内边距，表格贴边；空提示与加载中由样式留边）。标题保留 v2 标题的 dmr-h2 类。"""
    box = kit.Panel(title, subtitle=subtitle, marker=marker, icon=icon, flush=True)
    box.root.classes("dmr-gridpanel")
    box.title.classes("dmr-h2")
    return box


def build(shell: Shell) -> None:
    if EV.is_engine(shell.controller.state, shell.controller.env_hint):  # 引擎模式另一套版面（§6.4 持仓页）
        build_engine(shell)
        return
    controller = shell.controller
    config = shell.console.config
    dialogs = OpDialogs(shell)
    feed = OrdersFeed(controller, shell.console.clock.now_ms)
    row_buttons: dict[str, list[ui.button]] = {"partial_close": [], "close_one": []}
    rows_rendered = {"positions": -1}
    takeover_rendered = {"positions": -1, "external": -1}
    takeover_buttons: list[tuple[str, ui.button]] = []
    reason_labels: dict = {}
    views: dict[str, _GroupView] = {}
    rendered = {"positions": -1, "external": -1, "orders": -1}

    async def refresh() -> None:
        await feed.refresh()
        await shell.refresh_now()

    header = shell.page_header(tr(PAGE_TITLE), tr(SUBTITLE), icon="o_account_balance_wallet")
    header.title.classes("dmr-page-title")
    with header.actions:
        shell.utility_button(tr("刷新"), refresh, "btn-refresh")

    with shell.body:
        with kit.kpi_grid(marker="pos-kpis").classes("dmr-pos-kpis"):
            tiles = {key: kit.kpi_tile(tr(label), icon=icon, marker=f"pos-kpi-{key}") for key, label, icon, _ in KPI_TILES}
        for key, _, _, unit in KPI_TILES:
            if unit:
                kpi_unit(tiles[key], unit).mark(f"pos-kpi-{key}-unit")
        nav = SectionNav(label=tr(SECTION_NAV_LABEL), marker="pos-jump")

        with ui.element("div").classes("dmr-pos-ops").mark("pos-ops"):
            with kit.panel(tr("持仓操作"), icon="o_tune", marker="rowops") as rowops_panel:
                rowops_panel.root.classes("dmr-rowops")
                rowops_panel.title.classes("dmr-h2")
                rowops_reason = kit.kernel_text(ui.label("").classes("dmr-reason dmr-kernel-text").mark("rowops-reason"))
                rowops = ui.column().classes("w-full gap-0 dmr-pos-oplist")
            with kit.panel(tr("待确认与接管仓操作"), subtitle=tr(TAKEOVER_HINT), icon="o_rule", marker="takeoverops") as takeover_panel:
                takeover_panel.root.classes("dmr-rowops")
                takeover_panel.title.classes("dmr-h2")
                takeover_rows = ui.column().classes("w-full gap-0 dmr-pos-oplist")

        sections: dict[str, ui.element] = {}
        for skey, _, keys in SECTIONS:
            with ui.element("div").classes(f"dmr-pos-section dmr-pos-section--{skey}").mark(f"pos-section-{skey}") as box:
                sections[skey] = box
                for key in keys:
                    panel = _grid_panel(tr(GROUP_TITLES[key]), subtitle=tr(GROUP_HINTS[key]), marker=f"group-{key}")
                    panel.root.classes("dmr-pos-group")
                    panel.title.mark(f"group-title-{key}")
                    with panel.body:
                        slot = GridSlot(f"grid-{key}", f"empty-{key}", lambda rows, key=key: position_grid_options(key, rows))
                    views[key] = _GroupView(panel.title, slot, panel)
                if skey == "unprotected":
                    unprotected_panel = _grid_panel(
                        tr("无保护持仓"), subtitle=tr("登记仓（接管中、托管中、平仓中）里没有任何保护的持仓，与各组表里标红的行相同"),
                        marker="pos-unprotected", icon="o_gpp_maybe")
                    unprotected_panel.root.classes("dmr-pos-wide")
                    with unprotected_panel.body:
                        unprotected_slot = GridSlot("grid-unprotected", "empty-unprotected",
                                                    lambda rows: position_grid_options("strategy", rows),
                                                    empty_text=N_("（没有无保护的登记持仓）"))
                elif skey == "orders":
                    orders_panel = _grid_panel(tr("挂单"), subtitle=snapshot_text(None), marker="pos-orders", icon="o_receipt_long")
                    orders_panel.root.classes("dmr-pos-wide")
                    with orders_panel.body:
                        orders_error = kit.kernel_text(ui.label("").classes("dmr-part-errors dmr-kernel-text dmr-pos-orders-error")
                                                       .mark("orders-error"))
                        orders_error.props["role"] = "status"
                        orders_slot = GridSlot("grid-orders", "empty-orders", order_grid_options, empty_text=N_("（交易所没有挂单）"))

        with kit.panel(tr("口径说明"), icon="o_info", marker="pos-method") as method_panel:
            method_panel.root.classes("dmr-pos-method")
            for note in METHOD_NOTES:
                ui.label(tr(note)).classes("dmr-hint dmr-pos-method__item")

    for skey, text, _ in SECTIONS:
        nav.add(skey, tr(text), sections[skey])

    def rebuild_rows() -> None:
        rowops.clear()
        row_buttons["partial_close"], row_buttons["close_one"] = [], []
        managed = [p for p in (controller.positions or []) if isinstance(p, dict) and p.get("status") == "managed"]
        with rowops:
            if not managed:
                ui.label(tr("（没有托管持仓）") if controller.loaded("positions") else tr("加载中…")).classes(
                    "dmr-empty" if controller.loaded("positions") else "dmr-empty dmr-loading").mark("rowops-empty")
            for pos in managed:
                with ui.row().classes("items-center gap-2 dmr-pos-oprow").mark(f"rowop-{pos.get('id')}"):
                    ui.label(tr("{symbol} {side} · 数量 {qty}").format(
                        symbol=pos.get('symbol', ''), side=L.label_of(L.SIDE_LABELS, pos.get('side')), qty=pos.get('qty', ''))
                    ).classes("dmr-rowop-name")
                    with ui.row().classes("items-center gap-2 no-wrap dmr-pos-opbtns"):  # 一行的按钮成组：折行时一起折
                        partial = ui.button(tr("部分平仓"), on_click=lambda pos=pos: dialogs.open_partial(pos)).props(
                            "dense no-caps outline color=dmr-action-text").mark(f"btn-partial-{pos.get('id')}")  # 次要（紧凑）
                        one = ui.button(tr("平掉此仓"), on_click=lambda pos=pos: dialogs.open_close_one(pos)).props(
                            "dense no-caps unelevated color=dmr-danger text-color=dmr-on-danger").classes("dmr-btn-danger").mark(
                            f"btn-closeone-{pos.get('id')}")  # 危险（紧凑）：保持红色实心，加底边粗条与粗体
                        with_icon(one, DANGER_ICON)  # P-93：前置图标，名字仍是「平掉此仓」
                    row_buttons["partial_close"].append(partial)
                    row_buttons["close_one"].append(one)

    def rebuild_takeover_rows() -> None:
        takeover_rows.clear()
        takeover_buttons.clear()
        reason_labels.clear()
        items = [p for p in list(controller.positions or []) + list(controller.external or []) if O.position_actions(p)]
        with takeover_rows:
            if not items:
                ui.label(tr("（没有待确认或接管的持仓）") if controller.loaded("positions") and controller.loaded("external")
                         else tr("加载中…")).classes(
                    "dmr-empty" if controller.loaded("positions") and controller.loaded("external") else "dmr-empty dmr-loading").mark(
                    "takeoverops-empty")
            for pos in items:
                pid = pos.get("id")
                with ui.row().classes("items-center gap-2 dmr-pos-oprow").mark(f"rowop-t-{pid}"):
                    reason = pos.get("pending_reason")
                    suffix = (tr(" · {reason}").format(reason=L.label_of(L.PENDING_REASON_LABELS, reason))
                              if pos.get("status") == "pending" and reason else "")
                    name = tr("{symbol} {side} · 数量 {qty}").format(
                        symbol=pos.get('symbol', ''), side=L.label_of(L.SIDE_LABELS, pos.get('side')), qty=pos.get('qty', ''))
                    ui.label(tr("{name} · {status}{suffix}").format(
                        name=name, status=L.label_of(L.POSITION_STATUS_LABELS, pos.get('status')), suffix=suffix)).classes("dmr-rowop-name")
                    keys = O.position_actions(pos)
                    with ui.row().classes("items-center gap-2 no-wrap dmr-pos-opbtns"):  # 一行的按钮成组：折行时一起折
                        for key in keys:
                            marker = {"hand_stop_to_system": "handstop", "cancel_takeover": "canceltakeover"}.get(key, key)
                            button = ui.button(tr(L.OPERATION_LABELS[key]), on_click=lambda pos=pos, key=key: open_op(key, pos)).props(
                                "dense no-caps outline color=dmr-action-text").mark(f"btn-{marker}-{pid}")  # 次要（紧凑）
                            takeover_buttons.append((key, button))
                    reason_label = kit.kernel_text(ui.label("").classes("dmr-reason dmr-kernel-text").mark(f"takeover-reason-{pid}"))
                    reason_labels[pid] = (reason_label, keys)

    def open_op(key: str, pos: dict) -> None:
        if key == "cancel_takeover":
            dialogs.open_cancel_takeover(pos)
        else:
            dialogs.open_position_op(key, pos)

    def update_row_states() -> None:
        tstates = position_action_states(controller.state, controller.link.status, operations_enabled=controller.operations_enabled)
        for key, button in takeover_buttons:
            button.enabled = tstates[key].enabled
        for label, keys in reason_labels.values():
            label.set_text(tr("；").join(tr("{label}：{reason}").format(label=tstates[k].label, reason=tstates[k].reason)
                                         for k in keys if not tstates[k].enabled))
        states = row_action_states(controller.state, controller.link.status, operations_enabled=controller.operations_enabled)
        for key, buttons in row_buttons.items():
            for button in buttons:
                button.enabled = states[key].enabled
        reasons = [tr("{label}：{reason}").format(label=s.label, reason=s.reason) for s in states.values() if not s.enabled]
        rowops_reason.set_text(tr("；").join(reasons))

    def update_positions(loaded: bool) -> None:
        groups = controller.position_groups()
        for group in groups:
            view = views[group.key]
            view.title.set_text(tr(COUNT_TITLE).format(title=group.title, count=len(group.rows)) if loaded else group.title)
            view.slot.show(list(group.rows), loaded=loaded)
            if group.rows:
                view.panel.root.classes(add="dmr-pos-group--rows")
            else:
                view.panel.root.classes(remove="dmr-pos-group--rows")
        flagged = unprotected_rows(groups)
        unprotected_panel.set_title(tr(COUNT_TITLE).format(title=tr("无保护持仓"), count=len(flagged)) if loaded else tr("无保护持仓"))
        unprotected_panel.set_tone("danger" if flagged else "neutral")
        unprotected_slot.show(flagged, loaded=loaded)
        for key, values in position_kpis(controller.positions, controller.external, groups, loaded=loaded).items():
            tile = tiles[key]
            tile.set_value(values["value"], sub=values["sub"], value_tone=values["value_tone"], tone=values["tone"])
            tile.set_hint(values["hint"])
        if loaded:
            counts = section_counts(groups)
            pending = len(next((g.rows for g in groups if g.key == "pending"), ()))
            for skey, _, _ in SECTIONS:
                if skey in counts:
                    tone = ("danger" if skey == "unprotected" and counts[skey] else
                            "warn" if skey == "external" and pending else "neutral")
                    nav.set_count(skey, str(counts[skey]), tone)

    def update_orders() -> None:
        if rendered["orders"] != feed.version:
            rendered["orders"] = feed.version
            rows = order_rows(feed.data, tz=controller.tz)
            orders_slot.show(rows, loaded=feed.loaded)
            orders_panel.set_title(tr(COUNT_TITLE).format(title=tr("挂单"), count=len(rows)) if feed.loaded else tr("挂单"))
            orders_panel.set_subtitle(snapshot_text(feed.data, tz=controller.tz))
            if feed.loaded:
                nav.set_count("orders", str(len(rows)))
        orders_error.set_text(tr("挂单：{error}").format(error=feed.error) if feed.error else "")

    def update() -> None:
        if rows_rendered["positions"] != controller.versions["positions"]:
            rows_rendered["positions"] = controller.versions["positions"]
            rebuild_rows()
        if (takeover_rendered["positions"], takeover_rendered["external"]) != (controller.versions["positions"], controller.versions["external"]):
            takeover_rendered.update(positions=controller.versions["positions"], external=controller.versions["external"])
            rebuild_takeover_rows()
        update_row_states()
        update_orders()
        if (rendered["positions"], rendered["external"]) == (controller.versions["positions"], controller.versions["external"]):
            return
        rendered.update(positions=controller.versions["positions"], external=controller.versions["external"])
        update_positions(controller.loaded("positions") and controller.loaded("external"))

    async def poll_orders() -> None:
        await feed.refresh_if_due(max_age_s=config.poll_interval_s * 0.8)

    shell.add_poller(poll_orders)
    shell.add_updater(update)
    ui.timer(0.01, feed.refresh, once=True)


# ------------------------------------------------------------------ 引擎模式（P4，接口约定 §6.4 持仓页）

ENGINE_SUBTITLE = N_("引擎记录的持仓和账户里引擎没有记录的仓；行内操作是否可用以内核判定为准")


def build_engine(shell: Shell) -> None:
    """引擎模式的持仓页：三组（策略开仓、接管、账户里有而引擎没有记录；引擎记录的仓归属认不出时另列「其他引擎持仓」），
    分组、行、列、数字卡全部由 ``engineviews`` 给出。行内只有「部分平仓」「平掉此仓」（只对引擎记录的托管仓）；
    五个逐仓接管按钮那一块不建（引擎接管不走内核的接管流程）。「账户里有、引擎没有记录」一组没有任何按钮。"""
    controller = shell.controller
    tz = shell.console.tz
    dialogs = OpDialogs(shell)
    row_buttons: dict[str, list[ui.button]] = {"partial_close": [], "close_one": []}
    rendered = {"positions": None, "rows": None}
    groups_box: dict[str, Any] = {}

    header = shell.page_header(tr(PAGE_TITLE), tr(ENGINE_SUBTITLE), icon="o_account_balance_wallet")
    header.title.classes("dmr-page-title")
    with header.actions:
        shell.utility_button(tr("刷新"), shell.refresh_now, "btn-refresh")

    with shell.body:
        # 第二阶段 C-5 第 1 条：页头下的两行提示——行情是引擎上一轮哪个时刻的值；持仓币的合约已不可交易（只提示）
        engine_notes = {key: ui.label("").classes("dmr-eng-note" + (" dmr-eng-note--warn" if key == "no_market" else "")).mark(
            f"pos-engine-note-{key}") for key in ("quote", "no_market")}
        for label in engine_notes.values():
            label.set_visibility(False)
        with kit.kpi_grid(marker="pos-kpis").classes("dmr-pos-kpis"):
            kpis = {card.key: kit.kpi_tile(card.title, marker=f"pos-kpi-{card.key}")
                    for card in EV.engine_position_kpis(None, None)}
        with kit.panel(tr("持仓操作"), icon="o_tune", marker="rowops") as rowops_panel:
            rowops_panel.root.classes("dmr-rowops")
            rowops_panel.title.classes("dmr-h2")
            rowops_reason = kit.kernel_text(ui.label("").classes("dmr-reason dmr-kernel-text").mark("rowops-reason"))
            rowops = ui.column().classes("w-full gap-0 dmr-pos-oplist")
        groups_holder = ui.column().classes("w-full gap-3")

    def engine_managed() -> list[dict]:
        """行内按钮只给引擎记录的托管仓（与缺省模式「持仓操作」同一条件：状态是托管中）。"""
        return [p for p in (controller.positions or []) if isinstance(p, dict) and p.get("status") == "managed"]

    def rebuild_rows() -> None:
        rowops.clear()
        row_buttons["partial_close"], row_buttons["close_one"] = [], []
        managed = engine_managed()
        with rowops:
            if not managed:
                ui.label(tr("（没有托管持仓）") if controller.loaded("positions") else tr("加载中…")).classes(
                    "dmr-empty" if controller.loaded("positions") else "dmr-empty dmr-loading").mark("rowops-empty")
            for pos in managed:
                with ui.row().classes("items-center gap-2 dmr-pos-oprow").mark(f"rowop-{pos.get('id')}"):
                    ui.label(tr("{symbol} {side} · 数量 {qty}").format(
                        symbol=pos.get("symbol", ""), side=L.label_of(L.SIDE_LABELS, pos.get("side")), qty=pos.get("qty", ""))
                    ).classes("dmr-rowop-name")
                    with ui.row().classes("items-center gap-2 no-wrap dmr-pos-opbtns"):
                        partial = ui.button(tr("部分平仓"), on_click=lambda pos=pos: dialogs.open_partial(pos)).props(
                            "dense no-caps outline color=dmr-action-text").mark(f"btn-partial-{pos.get('id')}")
                        one = ui.button(tr("平掉此仓"), on_click=lambda pos=pos: dialogs.open_close_one(pos)).props(
                            "dense no-caps unelevated color=dmr-danger text-color=dmr-on-danger").classes("dmr-btn-danger").mark(
                            f"btn-closeone-{pos.get('id')}")
                        with_icon(one, DANGER_ICON)
                    row_buttons["partial_close"].append(partial)
                    row_buttons["close_one"].append(one)

    def update_row_states() -> None:
        states = row_action_states(controller.state, controller.link.status, operations_enabled=controller.operations_enabled)
        for key, buttons in row_buttons.items():
            for button in buttons:
                button.enabled = states[key].enabled
        reasons = [tr("{label}：{reason}").format(label=s.label, reason=s.reason) for s in states.values() if not s.enabled]
        rowops_reason.set_text(tr("；").join(reasons))

    def show_groups(loaded: bool) -> None:
        groups = EV.engine_position_groups(controller.positions, controller.external, tz=tz)
        groups_holder.clear()
        groups_box.clear()
        with groups_holder:
            for group in groups:
                panel = _grid_panel(tr(COUNT_TITLE).format(title=group.title, count=len(group.rows)) if loaded else group.title,
                                    subtitle=group.hint, marker=f"group-{group.key}")
                panel.root.classes("dmr-pos-group")
                panel.title.mark(f"group-title-{group.key}")
                if group.key == "untracked":
                    panel.set_tone("warn" if group.rows else "neutral")
                with panel.body:
                    slot = GridSlot(f"grid-{group.key}", f"empty-{group.key}",
                                    lambda rows, key=group.key: EV.engine_position_grid_options(key, rows))
                    slot.show(list(group.rows), loaded=loaded)
                groups_box[group.key] = panel
        for card in EV.engine_position_kpis(controller.positions, controller.external) if loaded else []:
            tile = kpis.get(card.key)
            if tile is not None:
                tile.set_value(card.value, sub=card.sub, tone=card.tone)

    def show_engine_notes() -> None:
        notes = {key: text for key, text, _tone in EV.positions_notes(controller.positions, controller.state, tz=tz)}
        for key, label in engine_notes.items():
            label.set_text(notes.get(key, ""))
            label.set_visibility(key in notes)

    def update() -> None:
        show_engine_notes()
        if rendered["rows"] != controller.versions["positions"]:
            rendered["rows"] = controller.versions["positions"]
            rebuild_rows()
        update_row_states()
        key = (controller.versions["positions"], controller.versions["external"], controller.loaded("positions"),
               controller.loaded("external"))
        if rendered["positions"] != key:
            rendered["positions"] = key
            show_groups(controller.loaded("positions") and controller.loaded("external"))

    shell.add_updater(update)

"""操作日志页：每次操作的时间、操作人、结果（来自内核的审计日志，按编号倒序）；可翻更旧的一页。下方是告警。

「加载更多」和「刷新」一样不改变内核状态，但失联时同样禁用；翻到头也禁用。

从总览「查看全部」进来（P-93，``/oplog?section=alerts``，路由不变）：两张表的数据都到了、排好版之后，在「告警」标题里放一个
不带文字的聚焦点（tabindex=-1 + autofocus），浏览器把焦点放到告警表上方并把它滚进视野。数据是页面打开后才到的，浏览器
处理 ``#锚点`` 时告警表上方还是空的，所以不用页内锚点；也不用页面脚本。只做一次，之后翻页、刷新都不再移动焦点。

v3 版面（W2-G3）：页头（标题、新鲜度、刷新）→ 四个指标块 → 分区跳转 → 「操作日志」面板（条数、加载更多）→ 「告警」面板
（级别筛选：全部、严重、警告、提示）。两个面板都始终可见。

- 级别筛选只在页面里按内核给的级别代码筛（不请求内核）；筛选按钮按「不改变内核状态的按钮」处理，失联时同样禁用。
  筛出来为空但其实有告警时写「没有这个级别的告警」，没有任何告警时仍是「（暂无告警）」。
- 告警已读（告警铃清零）：``section=alerts`` 进来由外壳自动记；直接打开本页、告警面板不在视野里时不算看过（与 W1-B
  外壳约定相同）。以下三种情况视为已查看告警面板，调用外壳的 ``mark_alerts_seen()``：
  - 告警面板确实显示在视野里：面板里放一个 Quasar ``q-intersection`` 观察点（浏览器原生 IntersectionObserver，不是页面
    脚本），它报告「进入视野」后，两张表的数据都到了、又连续保持在视野里超过 ``FOCUS_SETTLE_TICKS`` 个刷新周期（表格
    排好版后它可能被推出视野，届时浏览器会报告「离开」）；
  - 点分区跳转里的「告警」；
  - 使用级别筛选。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from fastapi.responses import RedirectResponse
from nicegui import ui

from dmr_console import labels as L
from dmr_console import prefs
from dmr_console.app import TITLE, ConsoleUi
from dmr_console.components import kit
from dmr_console.components.gridslot import GridSlot
from dmr_console.components.grids import alert_grid_options, oplog_grid_options
from dmr_console.fmt import DASH, fmt_clock, fmt_time
from dmr_console.i18n import N_, tr, trn
from dmr_console.pages.positions import SectionNav
from dmr_console.pages.shell import Shell, bell_tone, enter, new_alerts
from dmr_console.views import alert_rows

PARTS = ("state", "oplog", "alerts")
ALERTS_SECTION = "alerts"  # /oplog?section=alerts：总览「查看全部」进来时把焦点放到告警表（P-93）
FOCUS_SETTLE_TICKS = 2  # 两张表的数据到齐后再等几个刷新周期才聚焦：让浏览器把两张表排好版，页面高度稳定
PAGE_TITLE = N_("操作日志")
SUBTITLE = N_("内核审计日志（按编号倒序，可继续加载更早的记录）与最近的告警")
LEVEL_CODES = ("critical", "warning", "info")  # 筛选按钮的先后：全部、严重、警告、提示（文字取 labels.ALERT_LEVEL_LABELS）
LEVEL_ALL = "all"
LEVEL_FILTER_NAME = N_("告警级别")
FILTERED_EMPTY = N_("（没有这个级别的告警）")
KPI_TILES = (("count", N_("操作记录"), "o_fact_check"), ("latest", N_("最近一次操作"), "o_schedule"),
             ("alerts", N_("告警（最近）"), "o_notifications"), ("unread", N_("未读告警"), "o_mark_email_unread"))


def level_counts(alerts: Any) -> dict[str, int]:
    """内核给的告警按级别代码计数（不认识的级别只计入合计）。"""
    items = [a for a in alerts if isinstance(a, Mapping)] if isinstance(alerts, list) else []
    counts = {code: sum(1 for a in items if a.get("level") == code) for code in LEVEL_CODES}
    counts["total"] = len(items)
    return counts


def filter_alerts(alerts: Any, level: str) -> list[Mapping]:
    """按级别代码筛（「全部」原样返回内核给的列表）。只在页面里筛，不请求内核。"""
    items = [a for a in alerts if isinstance(a, Mapping)] if isinstance(alerts, list) else []
    return items if level == LEVEL_ALL else [a for a in items if a.get("level") == level]


def level_summary(counts: Mapping[str, int]) -> str:
    return tr("共 {total} 条 · 严重 {critical} · 警告 {warning} · 提示 {info}").format(**{k: counts.get(k, 0) for k in
                                                                                     ("total", *LEVEL_CODES)})


def oplog_kpis(oplog: Sequence[Mapping], alerts: Any, *, loaded_oplog: bool, loaded_alerts: bool, unread: int,
               unread_tone: str, tz: Any = None) -> dict[str, dict[str, str]]:
    """四个指标块的文字与语气（只计数与格式化）。没取到的部分是「—」加「加载中…」。"""
    loading = {"value": DASH, "sub": tr("加载中…"), "hint": "", "tone": "neutral"}
    out: dict[str, dict[str, str]] = {}
    if loaded_oplog:
        ids = [item.get("id") for item in oplog if isinstance(item.get("id"), int) and not isinstance(item.get("id"), bool)]
        newest = oplog[0] if oplog else None
        out["count"] = {"value": str(len(oplog)), "hint": "", "tone": "neutral",
                        "sub": tr("编号 {first} – {last}").format(first=min(ids), last=max(ids)) if ids else tr("暂无记录")}
        if newest is None:
            out["latest"] = {"value": DASH, "sub": tr("暂无记录"), "hint": "", "tone": "neutral"}
        else:
            at = newest.get("at_ms")
            stamp = fmt_time(at, tz)
            parts = [str(newest.get(k)) for k in ("action", "operator") if isinstance(newest.get(k), str) and newest.get(k)]
            out["latest"] = {"value": fmt_clock(at, tz), "sub": stamp[:10] if stamp != DASH else DASH,
                             "hint": tr("、").join(parts), "tone": "neutral"}
    else:
        out["count"], out["latest"] = dict(loading), dict(loading)
    if loaded_alerts:
        counts = level_counts(alerts)
        out["alerts"] = {"value": str(counts["total"]), "hint": "", "tone": "danger" if counts["critical"] else "neutral",
                         "sub": tr("严重 {critical} · 警告 {warning} · 提示 {info}").format(**{k: counts[k] for k in LEVEL_CODES})}
        out["unread"] = {"value": str(unread), "sub": tr("自本会话上次查看告警以来"), "hint": "",
                         "tone": kit.tone_of(unread_tone) if unread else "ok"}
    else:
        out["alerts"], out["unread"] = dict(loading), dict(loading)
    return out


class _AlertSlot(GridSlot):
    """告警表位：筛选后为空（但其实有告警）时说明「没有这个级别的告警」；没有任何告警时仍是原来的空提示。"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._plain_empty = self._empty_text

    def show_alerts(self, rows: list[dict[str, Any]], *, loaded: bool, filtered_out: bool) -> None:
        self._empty_text = FILTERED_EMPTY if filtered_out else self._plain_empty
        self.show(rows, loaded=loaded)


def register(console: ConsoleUi) -> None:
    @ui.page("/oplog", title=f"操作日志 · {TITLE}")
    def oplog_page(section: str | None = None):
        shell = enter(console, page="oplog", parts=PARTS)
        if isinstance(shell, RedirectResponse):
            return shell
        build(shell, focus_alerts=section == ALERTS_SECTION)
        shell.start()


def build(shell: Shell, *, focus_alerts: bool = False) -> None:
    controller = shell.controller
    rendered = {"oplog": -1, "alerts": -1, "level": LEVEL_ALL}
    focus = {"pending": focus_alerts, "ticks": 0}  # 「查看全部」进来：数据到齐、等表格排好版后聚焦一次
    level = {"value": LEVEL_ALL}
    seen = {"visible": False, "ticks": 0}  # 告警面板是否在视野里（q-intersection 报告）与连续保持的刷新周期数

    async def load_more() -> None:
        await controller.load_more_oplog()
        await shell._tick()  # noqa: SLF001 - 同一个外壳，翻页后立刻重画

    def choose_level(value: str) -> None:
        level["value"] = value
        shell.mark_alerts_seen()  # 操作员在用告警面板：视为已查看
        render_alerts()

    def on_alerts_visibility(value: Any) -> None:
        seen["visible"], seen["ticks"] = value is True, 0

    header = shell.page_header(tr(PAGE_TITLE), tr(SUBTITLE), icon="o_history")
    header.title.classes("dmr-page-title")
    with header.actions:
        shell.utility_button(tr("刷新"), shell.refresh_now, "btn-refresh")

    with shell.body:
        with kit.kpi_grid(marker="oplog-kpis").classes("dmr-four-kpis"):
            tiles = {key: kit.kpi_tile(tr(label), icon=icon, marker=f"oplog-kpi-{key}") for key, label, icon in KPI_TILES}
        kit.kernel_text(tiles["latest"].hint)  # 操作与操作人是内核原文
        nav = SectionNav(label=tr("页内分区"), marker="oplog-jump")

        with kit.panel(tr("操作日志"), subtitle=tr("每次操作的时间、操作人与结果，按编号倒序"), icon="o_list_alt",
                       marker="oplog-panel", flush=True) as log_panel:
            log_panel.root.classes("dmr-gridpanel")
            log_panel.title.classes("dmr-h2")
            with log_panel.actions:
                count = ui.label("").classes("dmr-hint dmr-num").mark("oplog-count")
                shell.utility_button(tr("加载更多"), load_more, "btn-load-more",
                                     extra_enabled=lambda: controller.loaded("oplog") and not controller.oplog_exhausted)
            log_slot = GridSlot("oplog-grid", "oplog-empty", oplog_grid_options, empty_text=N_("（暂无操作记录）"))

        with kit.panel(tr("告警"), subtitle=tr("加载中…"), icon="o_notifications_active", marker="alerts-panel",
                       flush=True) as alerts_panel:
            alerts_panel.root.classes("dmr-gridpanel dmr-alerts-panel")
            alerts_panel.title.classes("dmr-h2")
            with alerts_panel.actions:
                options = [(LEVEL_ALL, tr("全部"))] + [(code, tr(L.ALERT_LEVEL_LABELS[code])) for code in LEVEL_CODES]
                kit.segmented(options, value=LEVEL_ALL, label=tr(LEVEL_FILTER_NAME), on_change=choose_level,
                              marker="alerts-level", button_factory=shell.utility_button)
            # 告警面板确实显示在视野里时记为已读（见模块说明）：浏览器原生的可见性观察，不是页面脚本；1px、不参与排版
            sentinel = ui.element("q-intersection").classes("dmr-alerts-sentinel").mark("alerts-sentinel")
            sentinel.props["aria-hidden"] = "true"
            sentinel.on("visibility", lambda e: on_alerts_visibility(e.args))
            alerts_slot = _AlertSlot("alerts-grid", "alerts-empty", alert_grid_options, empty_text=N_("（暂无告警）"))
        alerts_title = alerts_panel.title

    nav.add("oplog", tr("操作记录"), log_panel.root)
    nav.add("alerts", tr("告警"), alerts_panel.root, on_click=shell.mark_alerts_seen)

    def render_alerts() -> None:
        rendered["alerts"], rendered["level"] = controller.versions["alerts"], level["value"]
        loaded = controller.loaded("alerts")
        if level["value"] == LEVEL_ALL:
            rows = controller.alert_rows()
        else:
            rows = alert_rows(filter_alerts(controller.alerts, level["value"]), tz=controller.tz)
        alerts_slot.show_alerts(rows, loaded=loaded, filtered_out=bool(loaded and not rows and level_counts(controller.alerts)["total"]))
        if loaded:
            counts = level_counts(controller.alerts)
            alerts_panel.set_subtitle(level_summary(counts))
            nav.set_count("alerts", str(counts["total"]), "danger" if counts["critical"] else "warn" if counts["warning"] else "neutral")

    def update() -> None:
        if rendered["oplog"] != controller.versions["oplog"]:
            rendered["oplog"] = controller.versions["oplog"]
            log_slot.show(controller.oplog_rows(), loaded=controller.loaded("oplog"))
            seen["ticks"] = 0  # 表格重排后告警面板可能被推出视野：重新等浏览器报告
        if controller.loaded("oplog"):
            loaded_n = len(controller.oplog)
            count.set_text(trn("已载入 {n} 条", loaded_n).format(n=loaded_n) + (tr("，已到最早一条") if controller.oplog_exhausted else ""))
            nav.set_count("oplog", str(loaded_n))
        if (rendered["alerts"], rendered["level"]) != (controller.versions["alerts"], level["value"]):
            render_alerts()
            seen["ticks"] = 0
        fresh = new_alerts(controller.alerts, prefs.alerts_seen(shell.browser_id))
        for key, values in oplog_kpis(controller.oplog, controller.alerts, loaded_oplog=controller.loaded("oplog"),
                                      loaded_alerts=controller.loaded("alerts"), unread=len(fresh), unread_tone=bell_tone(fresh),
                                      tz=controller.tz).items():
            tiles[key].set_value(values["value"], sub=values["sub"], tone=values["tone"])
            tiles[key].set_hint(values["hint"])
        if seen["visible"] and controller.loaded("oplog") and controller.loaded("alerts"):
            seen["ticks"] += 1  # 告警面板在视野里、两张表都到了，又连续保持了几个刷新周期：视为已查看
            if seen["ticks"] > FOCUS_SETTLE_TICKS and shell.new_alert_count():
                shell.mark_alerts_seen()
        else:
            seen["ticks"] = 0
        if focus["pending"] and controller.loaded("oplog") and controller.loaded("alerts"):
            focus["ticks"] += 1
            if focus["ticks"] > FOCUS_SETTLE_TICKS:  # 新插入的 autofocus 元素由浏览器聚焦，并把告警表滚进视野
                focus["pending"] = False
                with alerts_title:
                    ui.element("span").props("tabindex=-1 autofocus").classes("dmr-focus-target").mark("alerts-focus")

    shell.add_updater(update)

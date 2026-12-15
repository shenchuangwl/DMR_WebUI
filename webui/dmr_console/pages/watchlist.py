"""选币名单页：当日成员（合约、方向、分数、首次入选时间、是否已持仓、被避让的原因）、名单是否有效与有效期、最近拉取时间、被拒收的成员与原因。

数据只来自内核的 ``GET /watchlist``（内核自己拉取名单并做校验；避让原因由内核按模型 1 的预检逻辑算出，这里照显示，不另算）。
内核没有这个接口或暂时读不到时，页面上写明原因，外壳照常工作。

v3 版面（W2-G3）：页头（标题、新鲜度、刷新）→ 四个指标块（成员数、有效性、更新时间、被拒收数）→ 「名单成员」面板 →
「被拒收的成员」面板。v2 摘要的五行（有效与否、成员数、有效期、业务日、最近拉取）文字与标记不变，放进指标块与成员面板：
有效与否是「有效性」的主值、有效期是它的副行；最近拉取与业务日是「更新时间」的副行与说明；「成员 N 个」在成员面板标题栏右侧。
指标块只计数与格式化，不另算。遗留 #7：「分数」列放宽，长的避让原因与拒收原因换行显示全文。
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastapi.responses import RedirectResponse
from nicegui import ui

from dmr_console import engineviews as EV
from dmr_console.app import TITLE, ConsoleUi
from dmr_console.components import kit
from dmr_console.components.gridslot import GridSlot
from dmr_console.components.grids import rejected_grid_options, watchlist_grid_options
from dmr_console.fmt import DASH, fmt_clock
from dmr_console.i18n import N_, tr
from dmr_console.pages.shell import Shell, enter
from dmr_console.views import AVOID_NONE

PARTS = ("state",)
PAGE_TITLE = N_("选币名单")
SUBTITLE = N_("当日入选的合约、名单有效期与被拒收的成员；名单由内核拉取并校验，避让原因照内核原文")
STATUS_CLASSES = {"ok": "dmr-pos dmr-status-ok", "warn": "dmr-warn-text dmr-status-warn"}  # 与 v2 摘要第一行相同的类
# 引擎模式（P4，接口约定 §6.4 /watchlist）：成员面板的副标题——顺序和「没开仓的原因」一列的口径
ENGINE_MEMBERS_SUBTITLE = N_("按首次入选时间排序（内核给的顺序）；「没开仓的原因」只反映最近完成的那一轮，标黄的行有原因")
KPI_TILES = (("members", N_("成员数"), "o_format_list_numbered"), ("validity", N_("有效性"), "o_verified"),
             ("updated", N_("更新时间"), "o_update"), ("rejected", N_("被拒收数"), "o_block"))


def _members(data: Any) -> list[Mapping]:
    members = data.get("members") if isinstance(data, Mapping) else None
    return [m for m in members if isinstance(m, Mapping)] if isinstance(members, list) else []


def member_counts(data: Any) -> dict[str, int] | None:
    """成员数、已持仓数、需避让数（避让原因按内核原文判断，与成员表标黄的规则相同）、被拒收数；没取到名单时为 None。"""
    if not isinstance(data, Mapping):
        return None
    members = _members(data)
    rejected = data.get("rejected")
    avoid = [m.get("avoid_reason") for m in members]
    return {"members": len(members), "held": sum(1 for m in members if m.get("held") is True),
            "avoid": sum(1 for a in avoid if isinstance(a, str) and a and a != AVOID_NONE),
            "rejected": len([r for r in rejected if isinstance(r, Mapping)]) if isinstance(rejected, list) else 0}


def register(console: ConsoleUi) -> None:
    @ui.page("/watchlist", title=f"选币名单 · {TITLE}")
    def watchlist_page():
        shell = enter(console, page="watchlist", parts=PARTS)
        if isinstance(shell, RedirectResponse):
            return shell
        build(shell)
        shell.start()


def build(shell: Shell) -> None:
    controller = shell.controller
    config = shell.console.config
    rendered = {"watchlist": -1}
    status_tone = {"value": "", "kernel": False}
    engine_notes: dict[str, ui.label] = {}  # 第二阶段 C-5 第 2 条：页头提示（只在引擎模式建）

    async def refresh() -> None:
        await controller.refresh(PARTS)
        await controller.refresh_watchlist()
        await shell._tick()  # noqa: SLF001 - 同一个外壳，拉完立刻重画

    async def poll() -> None:
        await controller.refresh_watchlist_if_due(max_age_s=config.poll_interval_s * 0.8)

    header = shell.page_header(tr(PAGE_TITLE), tr(SUBTITLE), parts=("state", "watchlist"), icon="o_checklist")
    header.title.classes("dmr-page-title")
    with header.actions:
        shell.utility_button(tr("刷新"), refresh, "btn-refresh")

    with shell.body:
        error = kit.kernel_text(ui.label("").classes("dmr-part-errors dmr-kernel-text").mark("watchlist-error"))
        error.props["role"] = "status"
        # v2 摘要容器的类（dmr-wl-summary）留在指标块的网格上：摘要的五行现在就在这几个指标块与成员面板里
        with kit.kpi_grid(marker="wl-kpis").classes("dmr-four-kpis dmr-wl-summary"):
            tiles = {key: kit.kpi_tile(tr(label), icon=icon, marker=f"wl-kpi-{key}") for key, label, icon in KPI_TILES}
        status = tiles["validity"].value.mark("watchlist-status")
        valid_until = tiles["validity"].sub.mark("watchlist-valid-until")
        valid_until.classes("dmr-hint")
        fetched = tiles["updated"].sub.mark("watchlist-fetched")
        fetched.classes("dmr-hint")
        date = tiles["updated"].hint.mark("watchlist-date")
        date.classes("dmr-hint")

        if EV.is_engine(controller.state, controller.env_hint):
            # 第二阶段 C-5 第 2 条：合约清单更新时刻；单币种金额在引擎里不生效而表不空时的警示
            for key in ("rules", "per_symbol"):
                engine_notes[key] = ui.label("").classes("dmr-eng-note" + (" dmr-eng-note--warn" if key == "per_symbol" else "")).mark(
                    f"watchlist-engine-note-{key}")
                engine_notes[key].set_visibility(False)
            # 引擎模式：行由 EV.watchlist_rows 生成（原因码换成中文），列顺序把「首次入选时间」提到分数之前
            with kit.panel(tr("名单成员"), subtitle=tr(ENGINE_MEMBERS_SUBTITLE), icon="o_checklist",
                           marker="watchlist-members", flush=True) as members_panel:
                members_panel.root.classes("dmr-gridpanel")
                members_panel.title.classes("dmr-h2").mark("watchlist-members-title")
                with members_panel.actions:
                    count = ui.label("").classes("dmr-hint dmr-num").mark("watchlist-count")
                members_slot = GridSlot("watchlist-grid", "watchlist-empty", EV.engine_watchlist_grid_options,
                                        empty_text=N_("（名单里没有成员）"))
        else:
            with kit.panel(tr("名单成员"), subtitle=tr("按分数从高到低；标黄的行有避让原因（照内核原文）"), icon="o_checklist",
                           marker="watchlist-members", flush=True) as members_panel:
                members_panel.root.classes("dmr-gridpanel")
                members_panel.title.classes("dmr-h2").mark("watchlist-members-title")  # 成员表标题（P-93，M-176）
                with members_panel.actions:
                    count = ui.label("").classes("dmr-hint dmr-num").mark("watchlist-count")
                members_slot = GridSlot("watchlist-grid", "watchlist-empty", watchlist_grid_options, empty_text=N_("（名单里没有成员）"))
        with kit.panel(tr("被拒收的成员"), subtitle=tr("未通过内核校验、不进入名单的原始代码与原因"), icon="o_block",
                       marker="watchlist-rejected", flush=True) as rejected_panel:
            rejected_panel.root.classes("dmr-gridpanel")
            rejected_panel.title.classes("dmr-h2")
            rejected_slot = GridSlot("rejected-grid", "rejected-empty", rejected_grid_options, empty_text=N_("（无）"))

    def update_kpis(summary: dict[str, str]) -> None:
        counts = member_counts(controller.watchlist)
        members, rejected = tiles["members"], tiles["rejected"]
        if counts is None:
            members.set_value(DASH, sub=tr("加载中…") if not controller.loaded("watchlist") else "")
            rejected.set_value(DASH, sub=tr("加载中…") if not controller.loaded("watchlist") else "")
        else:
            members.set_value(str(counts["members"]), sub=tr("已持仓 {held} · 需避让 {avoid}").format(held=counts["held"], avoid=counts["avoid"]))
            rejected.set_value(str(counts["rejected"]), sub=tr("未通过内核校验，不进入名单"))
        tiles["validity"].set_tone({"ok": "ok", "warn": "warn"}.get(summary["tone"], "unknown"))
        data = controller.watchlist if isinstance(controller.watchlist, Mapping) else {}
        at = data.get("fetched_ms")
        tiles["updated"].set_value(fmt_clock(at, controller.tz) if isinstance(at, int) and not isinstance(at, bool) else DASH)

    def update() -> None:
        summary = controller.watchlist_summary()
        status.set_text(summary["status"])
        tone_classes = STATUS_CLASSES.get(summary["tone"], "")
        if tone_classes != status_tone["value"]:  # 只换语气类，指标块自己的类保留（v2 是整串替换）
            status.classes(remove=status_tone["value"], add=tone_classes)
            status_tone["value"] = tone_classes
        data = controller.watchlist if isinstance(controller.watchlist, Mapping) else {}
        kernel = data.get("valid") is False and isinstance(data.get("reason"), str) and bool(data.get("reason"))
        if kernel != status_tone["kernel"]:  # 「无效：<原因>」里的原因是内核原文
            if kernel:
                status.classes(add="dmr-kernel-text")
                status.props["lang"] = "zh-CN"
            else:
                status.classes(remove="dmr-kernel-text")
                status.props.pop("lang", None)
            status_tone["kernel"] = kernel
        count.set_text(summary["count"])
        valid_until.set_text(tr("有效期至：{time}").format(time=summary["valid_until"]))
        valid_until.set_visibility(True)
        date.set_text(tr("业务日：{date}").format(date=summary["date"]))
        date.set_visibility(True)
        fetched.set_text(tr("最近拉取：{age}").format(age=summary["fetched"]))
        fetched.set_visibility(True)
        error.set_text(tr("名单：{error}").format(error=controller.errors["watchlist"]) if "watchlist" in controller.errors else "")
        update_kpis(summary)
        if EV.is_engine(controller.state, controller.env_hint):
            notes = {k: text for k, text, _tone in EV.watchlist_notes(controller.watchlist, controller.state, tz=controller.tz)}
            for k, label in engine_notes.items():
                label.set_text(notes.get(k, ""))
                label.set_visibility(k in notes)
            # 引擎模式：读不到引擎账本时「是否持仓」显示占位，所以链路变了也要重画；单币种表或能力标记变了也重画（第二阶段）
            key = (controller.versions["watchlist"], EV.link_of(controller.state), EV.symbol_table_key(controller.state))
            if rendered["watchlist"] != key:
                rendered["watchlist"] = key
                loaded = controller.loaded("watchlist")
                members_slot.show(EV.watchlist_rows(controller.watchlist, controller.state, tz=controller.tz), loaded=loaded)
                rejected_slot.show(controller.rejected_rows(), loaded=loaded)
        elif rendered["watchlist"] != controller.versions["watchlist"]:
            rendered["watchlist"] = controller.versions["watchlist"]
            loaded = controller.loaded("watchlist")
            members_slot.show(controller.watchlist_rows(), loaded=loaded)
            rejected_slot.show(controller.rejected_rows(), loaded=loaded)

    shell.add_poller(poll)
    shell.add_updater(update)
    ui.timer(0.01, controller.refresh_watchlist, once=True)

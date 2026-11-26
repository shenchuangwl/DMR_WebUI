"""设置页（M5 配置页的基础版）：``GET /config`` 的全部项按分组列出，可编辑项逐项保存（``PUT /config/{key}``，需要操作席位）。

每项显示当前值、默认值、取值范围、单位、生效方式、是否影响已有持仓。模型 3 的项只读并注明「改档需要部署级开关」。
这里只检查输入的形状（整数、数字、合约代码拆分）；范围、冲突与开关一律由内核校验，内核给的中文原因原样显示。

P-14：列表上方一条工具带——按显示名或配置键过滤显示的搜索框、跳到各分组标题的锚点链接（页内 ``#`` 链接，浏览器原生滚动）；
每个可编辑项的输入值与当前值不同时在「保存」旁显示「未保存」，保存成功后消失。分组始终全部展开；过滤只切显隐，
不改任何条目的内容与先后；仍逐项保存，没有离开拦截。

v3（只改外观与结构；保存、校验、提示与席位规则不变）：
- 页头（标题「设置」、说明、更新时间，右侧「刷新」）；指标块：配置项、可编辑、只读、未保存的项数（只数，不另算）。
- 宽屏（≥ 1024px）左侧是固定的分组导航（搜索框 + 锚点列表，随页面滚动停在视口内），右侧每个分组一个面板，面板标题即
  原来的分组标题（文字与标记不变）；窄屏工具带仍在列表上方。DOM 顺序：席位原因、错误、工具带、无匹配、列表。
- P-95：每个输入控件（输入框、开关、下拉）以 ``aria-labelledby`` 指向本项可见的显示名，可访问名称等于可见标签；
  「保存」按钮名字不变，另以 ``aria-describedby`` 指向显示名。
- 国际化：控制台文字一律 ``tr``；内核给的组名、显示名、说明、生效方式、单位与原因原样显示，承载元素标 ``lang=zh-CN``
  或 ``dmr-kernel-text``。
"""
from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any

from fastapi.responses import RedirectResponse
from nicegui import ui

from dmr_console import configview as C
from dmr_console import labels as L
from dmr_console.app import TITLE, ConsoleUi
from dmr_console.components import kit
from dmr_console.fmt import DASH
from dmr_console.i18n import N_, tr
from dmr_console.pages.shell import Shell, enter
from dmr_console.state import NO_STATE_REASON, READ_ONLY_REASON, SEAT_REASON

PARTS = ("state",)
RETRY_MS = 5_000
PAGE_TITLE = N_("设置")
PAGE_HINT = N_("改动需要操作席位；每项的「生效」列说明何时生效、是否影响已有持仓。范围与冲突由内核校验。")
REFRESH_TEXT = N_("刷新")
# P-14 新增文字
SEARCH_LABEL = N_("搜索配置项")
SEARCH_PLACEHOLDER = N_("显示名或配置键")
NAV_CAPTION = N_("跳到分组")
NO_MATCH_TEXT = N_("没有匹配的配置项")
UNSAVED_TEXT = N_("未保存")
# v3 指标块：只数项数
KPI_LABELS = (("total", N_("配置项")), ("editable", N_("可编辑")), ("readonly", N_("只读")), ("unsaved", UNSAVED_TEXT))
M3_TIERS = (("ai", "m3_ai_tier", N_("AI 档"), L.M3_AI_TIER_LABELS), ("exec", "m3_exec_tier", N_("执行档"), L.M3_EXEC_TIER_LABELS))
M3_NOTE_TAIL = N_("（默认全关，本期模型 3 只预留，不能启动）")


def register(console: ConsoleUi) -> None:
    @ui.page("/settings", title=f"设置 · {TITLE}")
    def settings_page():
        shell = enter(console, page="settings", parts=PARTS)
        if isinstance(shell, RedirectResponse):
            return shell
        build(shell)
        shell.start()


def _meta(row: C.ConfigRow) -> str:
    parts = [tr("默认 {default}").format(default=row.default_text)]
    if row.range_text != DASH:
        parts.append(tr("范围 {range}").format(range=row.range_text))
    if row.unit:
        parts.append(tr("单位 {unit}").format(unit=row.unit))
    parts.append(tr("生效：{apply}").format(apply=row.apply_text))
    parts.append(row.affects_text)
    if row.required_for_live:
        parts.append(tr("实盘必须配置"))
    return " · ".join(parts)


def matches(row: C.ConfigRow, query: str) -> bool:
    """搜索（P-14）：显示名或配置键包含搜索词即匹配（去首尾空白、不分大小写）；空搜索词全部匹配。"""
    q = query.strip().casefold() if isinstance(query, str) else ""
    return not q or q in row.label.casefold() or q in row.key.casefold()


def comparable(row: C.ConfigRow, raw: Any) -> tuple:
    """「未保存」的比较口径（P-14）：输入框内容按与保存相同的解析结果比（10 与 10.0、btcusdt 与 BTCUSDT 相同）；
    解析不了（形状不对、空）就按去首尾空白的文字比。"""
    value, problem = C.parse_input(row, raw)
    if problem:
        return ("text", raw.strip() if isinstance(raw, str) else raw)
    if row.kind == "decimal" and isinstance(value, str):
        return ("value", Decimal(value))
    return ("value", value)


def counts(groups: list[C.ConfigGroup]) -> dict[str, int]:
    """指标块的项数（纯函数）：全部、可编辑、只读。"""
    rows = [row for group in groups for row in group.rows]
    editable = sum(1 for row in rows if row.editable)
    return {"total": len(rows), "editable": editable, "readonly": len(rows) - editable}


def _attr(element: ui.element, name: str, value: str) -> None:
    element.props[name] = value  # 原样写入 HTML 属性（不经 props 字符串解析）


def build(shell: Shell) -> None:
    controller = shell.controller
    actions = shell.actions
    state = {"loading": False, "loaded": False, "retry_ms": 0, "switch": False}
    saving: set[str] = set()
    buttons: list = []
    shown: list = []  # P-14：每组 (分组面板, 分组标题, 模型 3 分区或 None, [(行, 卡片)], 锚点链接)，供过滤切显隐
    unsaved_keys: set[str] = set()

    header = shell.page_header(tr(PAGE_TITLE), tr(PAGE_HINT), icon="o_settings")
    header.title.mark("page-header-title settings-title")
    with header.actions:
        shell.utility_button(tr(REFRESH_TEXT), lambda: load(), "btn-settings-refresh")
    with shell.body:
        with kit.kpi_grid(marker="cfg-kpis", dense=True).classes("dmr-set-kpis"):
            kpis = {key: kit.kpi_tile(tr(text), marker=f"cfg-kpi-{key}") for key, text in KPI_LABELS}
        with ui.element("div").classes("dmr-set-layout").mark("cfg-layout"):
            reason = ui.label("").classes("dmr-reason dmr-reason-warn").mark("settings-reason")
            error = kit.kernel_text(ui.label("").classes("dmr-reason dmr-field-error dmr-kernel-text").mark("settings-error"))
            _attr(error, "role", "status")
            with ui.element("div").classes("dmr-cfg-tools").mark("cfg-tools") as tools:  # P-14 工具带：搜索 + 分组锚点
                search = ui.input(tr(SEARCH_LABEL), placeholder=tr(SEARCH_PLACEHOLDER)).props(
                    "dense outlined type=search debounce=200 autocomplete=off").classes("dmr-cfg-search").mark("cfg-search")
                with search.add_slot("prepend"):
                    ui.icon("search").classes("dmr-cfg-search-icon")
                with ui.element("nav").classes("dmr-cfg-nav").mark("cfg-nav") as nav:
                    caption = ui.label(tr(NAV_CAPTION)).classes("dmr-cfg-nav-caption")
                    nav_links = ui.element("div").classes("dmr-cfg-nav-links")
                _attr(nav, "aria-labelledby", caption.html_id)
            tools.set_visibility(False)  # 配置读到之前不显示
            no_match = ui.label(tr(NO_MATCH_TEXT)).classes("dmr-empty dmr-cfg-no-match").mark("cfg-search-empty")
            no_match.set_visibility(False)
            container = ui.column().classes("w-full gap-3 dmr-cfg-list dmr-set-list").mark("cfg-list")
            with container:
                kit.skeleton(lines=4, marker="cfg-loading")  # 第一次读取成功时随列表一起清掉

    def can_edit_reason() -> str:
        data = controller.state
        if data is None:
            return tr(NO_STATE_REASON)
        if not controller.operations_enabled:
            return tr(READ_ONLY_REASON)
        seat = data.get("seat") if isinstance(data, dict) else None
        return "" if isinstance(seat, dict) and seat.get("mine") is True else tr(SEAT_REASON)

    def show_unsaved() -> None:
        n = len(unsaved_keys)
        kpis["unsaved"].set_value(str(n))
        kpis["unsaved"].set_tone("warn" if n else "neutral")

    def apply_filter() -> None:
        """按搜索词切显隐（P-14）：不匹配的项隐藏；一组都不匹配时连同分组面板、标题、模型 3 分区与锚点链接一起隐藏。"""
        query = search.value or ""
        any_shown = False
        for box, title, section, cards, link in shown:
            group_shown = False
            for row, card in cards:
                hit = matches(row, query)
                card.set_visibility(hit)
                group_shown = group_shown or hit
            box.set_visibility(group_shown)
            title.set_visibility(group_shown)
            link.set_visibility(group_shown)
            if section is not None:
                section.set_visibility(group_shown)
            any_shown = any_shown or group_shown
        tools.set_visibility(bool(shown))
        nav.set_visibility(any_shown)
        no_match.set_visibility(bool(shown) and not any_shown)

    search.on_value_change(lambda _e: apply_filter())

    def build_m3_section(group: C.ConfigGroup, switch: bool):
        """模型 3 分区：AI 档与执行档两组档位（默认全关）；部署级开关关着时只读并注明原因。"""
        by_key = {row.key: row for row in group.rows}
        with ui.column().classes("w-full gap-2 dmr-cfg-span dmr-cfg-m3").mark("m3-section") as section:
            for prefix, key, title, labels in M3_TIERS:
                row = by_key.get(key)
                if row is None:
                    continue
                choices = row.choices or tuple(labels)
                with ui.column().classes("w-full gap-1"):
                    ui.label(tr(title)).classes("dmr-rowop-name").mark(f"m3-{prefix}-title")
                    ui.label(tr("当前：{value}").format(value=L.label_of(labels, row.value))).classes("dmr-current").mark(
                        f"m3-{prefix}-current")
                    with ui.row().classes("items-center gap-2"):
                        for choice in choices:
                            current = " m3-opt-current" if choice == row.value else ""
                            ui.label(L.label_of(labels, choice)).classes(f"m3-opt{current}").mark(f"m3-{prefix}-opt-{choice}")
            if not switch:
                ui.label(tr(C.READONLY_NOTE) + tr(M3_NOTE_TAIL)).classes("dmr-hint").mark("m3-readonly-note")
        return section

    def build_row(row: C.ConfigRow):
        key = row.key
        with ui.column().classes("w-full gap-0 dmr-cfg-item").mark(f"cfg-row-{key}") as card:  # 卡片；≥1024 宽内部两列，DOM 顺序不变
            with ui.row().classes("items-center gap-2 dmr-cfg-main"):
                name = ui.label(row.label).classes("dmr-rowop-name").props("lang=zh-CN")  # 内核给的显示名：原文
                ui.label(key).classes("dmr-hint dmr-cfg-key")
            current = ui.label(row.value_text).classes("dmr-current dmr-cfg-main").mark(f"cfg-current-{key}")
            kit.kernel_text(ui.label(_meta(row)).classes("dmr-hint dmr-cfg-side dmr-kernel-text").mark(f"cfg-meta-{key}"))
            if row.note:
                ui.label(row.note).classes("dmr-hint dmr-cfg-side").props("lang=zh-CN")
            message = kit.kernel_text(ui.label("").classes("dmr-reason dmr-cfg-main dmr-kernel-text").mark(f"cfg-msg-{key}"))
            _attr(message, "role", "status")
            if not row.editable:
                ui.label(row.readonly_note).classes("dmr-hint dmr-cfg-side").mark(f"cfg-readonly-{key}")
                return card
            with ui.row().classes("items-center gap-2 dmr-cfg-main dmr-cfg-edit"):
                if row.kind == "bool":
                    field = ui.switch(value=bool(row.value))
                elif row.kind == "choice":
                    field = ui.select(list(row.choices), value=row.value if row.value in row.choices else None).props("dense")
                else:
                    field = ui.input(value=row.input_text).props("dense")
                field.mark(f"cfg-input-{key}")
                _attr(field, "aria-labelledby", name.html_id)  # P-95：可访问名称 = 可见的显示名
                saved = [field.value]  # 「未保存」的比较基准：起初是当前值，保存成功后是那次提交的输入

                async def save(row=row, field=field, current=current, message=message) -> None:
                    if row.key in saving:
                        return
                    raw = field.value
                    value, problem = C.parse_input(row, raw)
                    if problem:
                        message.set_text(tr("{label}：{problem}").format(label=row.label, problem=problem))
                        return
                    saving.add(row.key)
                    try:
                        outcome = await actions.set_config(row.key, value)
                    finally:
                        saving.discard(row.key)
                    if outcome.ok:
                        current.set_text(C.format_value(outcome.result.get("new", value)))
                        applies = outcome.result.get("applies")
                        message.set_text(tr("已保存：{applies}").format(applies=applies) if isinstance(applies, str) and applies
                                         else tr("已保存"))
                        saved[0] = raw
                        refresh_unsaved()
                    else:
                        message.set_text(outcome.text)

                save_button = shell.utility_button(tr("保存"), save, f"btn-save-{key}",
                                                   extra_enabled=lambda: can_edit_reason() == "").props(
                    remove="flat").props("outline color=dmr-action-text")  # 次要紧凑：描边，保留 dense
                _attr(save_button, "aria-describedby", name.html_id)
                buttons.append(save_button)
                unsaved = ui.label(tr(UNSAVED_TEXT)).classes("dmr-cfg-unsaved").mark(f"cfg-unsaved-{key}")  # P-14

        def refresh_unsaved() -> None:
            """输入值与当前值（或上次保存成功的输入）不同就显示「未保存」，卡片加警示左条；相同就收起。"""
            changed = comparable(row, field.value) != comparable(row, saved[0])
            unsaved.set_visibility(changed)
            if changed:
                card.classes(add="dmr-cfg-item-unsaved")
                unsaved_keys.add(key)
            else:
                card.classes(remove="dmr-cfg-item-unsaved")
                unsaved_keys.discard(key)
            show_unsaved()

        refresh_unsaved()
        field.on_value_change(lambda _e: refresh_unsaved())
        return card

    async def load() -> None:
        if state["loading"]:
            return
        state["loading"] = True
        try:
            items, problem = await actions.fetch_config()
        finally:
            state["loading"] = False
        error.set_text(tr("配置读取失败：{problem}").format(problem=problem) if items is None else "")
        if items is None:
            state["retry_ms"] = shell.console.clock.now_ms() + RETRY_MS  # 失败后隔几秒再试，不每秒敲内核
            return
        shell.forget_buttons(buttons)
        buttons.clear()
        container.clear()
        nav_links.clear()
        shown.clear()
        unsaved_keys.clear()
        switch = C.deploy_switch_on(controller.state)
        state["switch"] = switch
        groups = C.config_groups(items, deploy_switch=switch)
        for index, group in enumerate(groups):
            with container:
                heading = tr("{group}（{count}）").format(group=group.name, count=len(group.rows))
                with kit.panel(heading, marker=f"cfg-group-{index}", flush=True) as box:
                    box.root.classes("dmr-cfg-panel")
                    title = box.title.classes("dmr-cfg-group-title").props("lang=zh-CN")  # 组名是内核原文
                    title.mark(f"cfg-group-{index}-title cfg-group-title-{index}")
                    section = build_m3_section(group, switch) if group.name in C.READONLY_GROUPS else None
                    cards = [(row, build_row(row)) for row in group.rows]
            with nav_links:  # P-14 锚点：页内链接指向分组标题，点了由浏览器滚过去（STYLE_TAG 给标题留出固定页眉的高度）
                link = ui.link(group.name, title).classes("dmr-cfg-nav-link").props("lang=zh-CN").mark(f"cfg-nav-{index}")
            shown.append((box.root, title, section, cards, link))
        for key, value in counts(groups).items():
            kpis[key].set_value(str(value))
        show_unsaved()
        apply_filter()  # 重新读取后沿用当前搜索词
        state["loaded"] = True

    def update() -> None:
        reason.set_text(can_edit_reason())
        if state["loaded"] and C.deploy_switch_on(controller.state) != state["switch"]:
            state["loaded"] = False  # 部署级开关变了：按新的可改状态重画
        if (not state["loaded"] and not state["loading"] and not controller.link.status.lost
                and shell.console.clock.now_ms() >= state["retry_ms"]):
            asyncio.ensure_future(load())

    shell.add_updater(update)

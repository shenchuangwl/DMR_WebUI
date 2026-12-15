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
from dataclasses import replace
from decimal import Decimal
from typing import Any

from fastapi.responses import RedirectResponse
from nicegui import ui

from dmr_console import configview as C
from dmr_console import engineviews as EV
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
    解析不了（形状不对、空）就按去首尾空白的文字比。单币种金额表按（代码, 金额数值）比，写法、先后不同算相同（第二阶段 C-1）。"""
    value, problem = C.parse_input(row, raw)
    if problem:
        return ("text", raw.strip() if isinstance(raw, str) else raw)
    if row.kind == "decimal" and isinstance(value, str):
        return ("value", Decimal(value))
    if row.kind == "symbol_amounts" and isinstance(value, dict):
        return ("value", tuple(sorted((code, Decimal(amount)) for code, amount in value.items())))
    return ("value", value)


# 第二阶段（C-1 第 5 条、C-2 第 1a 条）：可空的布尔项在引擎模式下用三选一的下拉，选项键是下面三个（值见 TRI_VALUES）
TRI_VALUES = {"unset": None, "yes": True, "no": False}


def tri_key(value: Any) -> str:
    """可空布尔项的现值 → 下拉的选项键（空就是「未设（只记录）」）。"""
    return "yes" if value is True else "no" if value is False else "unset"


def field_value(row: C.ConfigRow, raw: Any) -> Any:
    """输入控件的值 → 交给 ``parse_input`` 的值：可空布尔项的三选一下拉换回 None / True / False，其余原样。"""
    if row.kind == "bool" and row.nullable:
        return TRI_VALUES.get(raw) if isinstance(raw, str) else None
    return raw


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
    state["role"] = EV.effective_role(controller.state)  # 引擎模式（P4）：按哪个角色置灰；角色变了重画
    saving: set[str] = set()
    buttons: list = []
    shown: list = []  # P-14：每组 (分组面板, 分组标题, 模型 3 分区或 None, [(行, 卡片)], 锚点链接)，供过滤切显隐
    unsaved_keys: set[str] = set()
    dynamic: list = []  # 第二阶段：随 /state 变的几行（设置版本、单币种金额警示），每次刷新时重算；清单重建时清空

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

    async def ask_engine_reauth() -> bool:
        """引擎模式（§6.4 /settings）：「真实模式确认」由否改是之前先弹口令框调 ``/auth/reauth``；成功才继续提交。
        第二阶段（C-2 第 5 条、WP-18 第 2 条）：框里加危险色一行「将用真实资金按原策略自动下单」、参数摘要、「我已知晓」勾选框
        （不勾时「确认」按钮禁用，提交前再判一次）和底部说明。"""
        with ui.dialog() as dialog, ui.card().classes("dmr-eng-reauth").mark("cfg-reauth-dialog"):
            ui.label(tr(EV.REAUTH_TITLE)).classes("dmr-h2")
            ui.label(tr(EV.LIVE_CONFIRM_DANGER)).classes("dmr-eng-live-warning").mark("cfg-reauth-danger")
            ui.label(EV.live_confirm_summary(controller.state)).classes("dmr-eng-note").mark("cfg-reauth-summary")
            ui.label(tr(EV.REAUTH_HINT)).classes("dmr-eng-note")
            password = ui.input(tr("口令"), password=True).props("dense autocomplete=current-password").mark("cfg-reauth-password")
            ack = ui.checkbox(tr(EV.LIVE_CONFIRM_ACK)).mark("cfg-reauth-ack")
            problem = kit.kernel_text(ui.label("").classes("dmr-reason dmr-field-error dmr-kernel-text").mark("cfg-reauth-message"))

            async def submit() -> None:
                if ack.value is not True:  # 没勾「我已知晓」：不提交（按钮本来就禁用，这里再兜一次）
                    return
                if not password.value:
                    problem.set_text(tr("请输入口令"))
                    return
                outcome = await actions.call("auth.reauth", "/auth/reauth", lambda _op: {"password": password.value},
                                             with_op_id=False)
                password.set_value("")
                if outcome.ok:
                    dialog.submit(True)
                else:
                    problem.set_text(outcome.text)

            with ui.row().classes("items-center gap-2"):
                confirm = ui.button(tr("确认"), on_click=submit).props("no-caps unelevated color=dmr-action").mark(
                    "cfg-reauth-confirm")
                ui.button(tr("取消"), on_click=lambda: dialog.submit(False)).props("no-caps flat").mark("cfg-reauth-cancel")
            confirm.disable()
            ack.on_value_change(lambda e: confirm.set_enabled(e.value is True))
            ui.label(tr(EV.LIVE_CONFIRM_AFTER)).classes("dmr-eng-note").mark("cfg-reauth-after")
        try:
            return (await dialog) is True
        finally:
            dialog.delete()

    async def ask_engine_confirm(row: C.ConfigRow, new_value: Any, clearing: bool) -> bool:
        """第二阶段（C-2 第 4 条，WP-18）：``EV.CONFIRM_KEYS`` 里的项在引擎模式下「保存」「清空」之前弹确认框：原值 → 新值、
        生效方式、引擎当前模式（真实用危险色）、估算；「确认保存 / 确认清空」才提交，「取消」不调接口。内核不另加强制确认
        （DEC-20261204-01）。"""
        view = EV.confirm_view(row, new_value, clearing, controller.state)
        with ui.dialog() as dialog, ui.card().classes("dmr-eng-reauth").mark("cfg-confirm-dialog"):
            ui.label(view.title).classes("dmr-h2").mark("cfg-confirm-title")
            ui.label(view.change).classes("dmr-eng-note").style("white-space: pre-line").mark("cfg-confirm-change")
            kit.kernel_text(ui.label(view.applies).classes("dmr-eng-note dmr-kernel-text").mark("cfg-confirm-applies"))
            ui.label(view.mode).classes("dmr-eng-live-warning" if view.mode_tone == "danger" else "dmr-eng-note").mark(
                "cfg-confirm-mode")
            for index, line in enumerate(view.estimates):
                ui.label(line).classes("dmr-eng-note").mark(f"cfg-confirm-estimate-{index}")
            with ui.row().classes("items-center gap-2"):
                ui.button(view.submit, on_click=lambda: dialog.submit(True)).props("no-caps unelevated color=dmr-action").mark(
                    "cfg-confirm-submit")
                ui.button(tr("取消"), on_click=lambda: dialog.submit(False)).props("no-caps flat").mark("cfg-confirm-cancel")
        try:
            return (await dialog) is True
        finally:
            dialog.delete()

    def build_engine_field(row: C.ConfigRow) -> ui.element:
        """引擎模式下两种新的输入控件（第二阶段）：单币种金额表用多行文本框（3–8 行高），可空的布尔项用三选一下拉
        （「未设（只记录）」/「是」/「否」，初值等于现值；不改动直接保存提交的是现值，为空就是 null）。"""
        if row.kind == "symbol_amounts":
            return ui.textarea(value=row.input_text).props(
                'dense outlined autogrow input-style="min-height: 4.5em; max-height: 12em"')
        options = {"unset": tr(C.NOT_SET_RECORD_ONLY), "yes": tr("是"), "no": tr("否")}
        return ui.select(options, value=tri_key(row.value)).props("dense")

    def engine_field_kind(row: C.ConfigRow) -> bool:
        return EV.is_engine(controller.state, controller.env_hint) and (
            row.kind == "symbol_amounts" or (row.kind == "bool" and row.nullable))

    def build_engine_amounts_extras(row: C.ConfigRow, current_value: list) -> None:
        """单币种金额一行（引擎模式）：输入框下面的写法提示；引擎能力标记里没有 per_symbol_notional 而表不空时的警示（随 /state 更新）。"""
        ui.label(tr(EV.SYMBOL_AMOUNTS_HINT)).classes("dmr-hint dmr-cfg-main").mark(f"cfg-hint-{row.key}")
        if row.key != EV.SYMBOL_AMOUNTS_KEY:
            return
        warning = ui.label(tr(EV.SYMBOL_AMOUNTS_UNSUPPORTED)).classes("dmr-eng-note dmr-eng-note--warn dmr-cfg-main").mark(
            "cfg-symbol-amounts-unsupported")

        def refresh() -> None:
            warning.set_visibility(EV.symbol_amounts_unsupported(controller.state, current_value[0]))

        refresh()
        dynamic.append(refresh)

    def build_engine_version_line() -> None:
        label = ui.label(EV.settings_version_text(controller.state)).classes("dmr-eng-note").mark("cfg-settings-version")
        dynamic.append(lambda: label.set_text(EV.settings_version_text(controller.state)))

    def build_engine_extras(row: C.ConfigRow, card: ui.element) -> None:
        """引擎模式每项多出的几行：已写给引擎的值（和现值不同时卡片标黄）、谁能改、「真实模式确认」旁那句提醒。"""
        effective, editors = EV.setting_texts(row)
        ui.label(effective).classes("dmr-hint dmr-cfg-side dmr-eng-effective").mark(f"cfg-effective-{row.key}")
        ui.label(editors).classes("dmr-hint dmr-cfg-side").mark(f"cfg-editors-{row.key}")
        if row.differs:
            card.classes(add="dmr-eng-differs")
        if row.key == EV.LIVE_CONFIRM_KEY:
            ui.label(tr(EV.LIVE_CONFIRM_WARNING)).classes("dmr-eng-live-warning dmr-cfg-side").mark("cfg-live-warning")

    def build_engine_warnings(key: str) -> ui.label:
        """引擎模式、可改的项：放 ``PUT /config`` 答复里 ``warnings`` 的一行（内核原文，警示色；P4 约定 §13.0 N8 / N12）。
        起初隐藏，每次内核答复之后由 ``show_engine_warnings`` 填写或收起。"""
        label = kit.kernel_text(ui.label("").classes("dmr-eng-note dmr-eng-note--warn dmr-cfg-main").mark(f"cfg-warnings-{key}"))
        label.set_visibility(False)
        return label

    def show_engine_warnings(label: ui.label | None, outcome: Any) -> None:
        """内核答复之后：成功而答复里有 ``warnings``（``EV.result_warnings``）就逐条显示，否则收起。缺省模式没有这一行
        （``label`` 是 None），什么也不做。"""
        if label is None:
            return
        warnings = EV.result_warnings(outcome.result) if outcome.ok else []
        label.set_text(tr("；").join(warnings))
        label.set_visibility(bool(warnings))

    def hide_engine_warnings(label: ui.label | None) -> None:
        """保存在内核答复之前就返回（输入不合格、口令框取消）：上一次的警告也收起（X1 §11 V14 (7) FR-C-R1）。缺省模式 None：不动。"""
        if label is not None:
            label.set_visibility(False)

    def build_role_blocked(row: C.ConfigRow, name: ui.label) -> None:
        """引擎模式、当前角色不在这一项的 editable_by 里：输入框和保存按钮照样摆出来但禁用，旁边写「只有项目总开发师能改」。
        置灰只是提示，内核另有判定（答 403 时显示内核原文）。"""
        key = row.key
        ui.label(tr(EV.DEVELOPER_ONLY)).classes("dmr-hint dmr-cfg-side").mark(f"cfg-readonly-{key}")
        with ui.row().classes("items-center gap-2 dmr-cfg-main dmr-cfg-edit"):
            if engine_field_kind(row):  # 第二阶段：单币种金额表、可空的布尔项（C-2 第 1、1a 条）
                field = build_engine_field(row)
            elif row.kind == "bool":
                field = ui.switch(value=bool(row.value))
            elif row.kind == "choice":
                field = ui.select(list(row.choices), value=row.value if row.value in row.choices else None).props("dense")
            else:
                field = ui.input(value=row.input_text).props("dense")
            field.mark(f"cfg-input-{key}")
            field.disable()
            _attr(field, "aria-labelledby", name.html_id)
            button = ui.button(tr("保存")).props("dense no-caps outline color=dmr-action-text").mark(f"btn-save-{key}")
            button.disable()
            _attr(button, "aria-describedby", name.html_id)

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
            if EV.is_engine(controller.state, controller.env_hint):  # 引擎模式：引擎用的值、谁能改；角色不够时禁用而不是不显示
                build_engine_extras(row, card)
                if EV.role_blocked(row, state["role"]):
                    build_role_blocked(row, name)
                    return card
            if not row.editable:
                ui.label(row.readonly_note).classes("dmr-hint dmr-cfg-side").mark(f"cfg-readonly-{key}")
                return card
            # 引擎模式：PUT /config 答复里的 warnings 显示在这一行（P4 约定 §13.0 N8 / N12）；缺省模式不建（None）
            warnings_label = build_engine_warnings(key) if EV.is_engine(controller.state, controller.env_hint) else None
            current_value = [row.value]  # 第二阶段：这一项的现值（单币种金额警示按它判；保存、清空成功后跟着变）
            with ui.row().classes("items-center gap-2 dmr-cfg-main dmr-cfg-edit"):
                if engine_field_kind(row):  # 第二阶段：单币种金额表、可空的布尔项（C-2 第 1、1a 条）
                    field = build_engine_field(row)
                elif row.kind == "bool":
                    field = ui.switch(value=bool(row.value))
                elif row.kind == "choice":
                    field = ui.select(list(row.choices), value=row.value if row.value in row.choices else None).props("dense")
                else:
                    field = ui.input(value=row.input_text).props("dense")
                field.mark(f"cfg-input-{key}")
                _attr(field, "aria-labelledby", name.html_id)  # P-95：可访问名称 = 可见的显示名
                saved = [field.value]  # 「未保存」的比较基准：起初是当前值，保存成功后是那次提交的输入

                async def ask_engine_second(row: C.ConfigRow, value: Any, clearing: bool) -> bool:
                    """第二阶段（WP-18）：引擎模式、``CONFIRM_KEYS`` 里的项先弹确认框；取消 → 行内写「已取消，没有提交」并收起警告行，
                    不调接口。不在 ``CONFIRM_KEYS`` 里或缺省模式：直接放行。"""
                    if not (EV.is_engine(controller.state, controller.env_hint) and EV.needs_engine_confirm(row)):
                        return True
                    saving.add(row.key)
                    try:
                        # 原值取这一项的现值（保存、清空成功之后跟着变，不是进页面时的值）
                        confirmed = await ask_engine_confirm(replace(row, value=current_value[0]), value, clearing)
                    finally:
                        saving.discard(row.key)
                    if not confirmed:
                        message.set_text(tr(EV.CONFIRM_CANCELLED))
                        hide_engine_warnings(warnings_label)
                    return confirmed

                async def save(row=row, field=field, current=current, message=message) -> None:
                    if row.key in saving:
                        return
                    raw = field.value
                    value, problem = C.parse_input(row, field_value(row, raw))
                    if problem:
                        message.set_text(tr("{label}：{problem}").format(label=row.label, problem=problem))
                        hide_engine_warnings(warnings_label)  # FR-C-R1
                        return
                    if EV.is_engine(controller.state, controller.env_hint) and EV.live_confirm_needs_reauth(row, value):
                        if row.key in saving:
                            return
                        saving.add(row.key)
                        try:
                            confirmed = await ask_engine_reauth()  # 「真实模式确认」由否改是：先重输口令，成功才提交
                        finally:
                            saving.discard(row.key)
                        if not confirmed:
                            message.set_text(tr("没有提交：需要先重新输入口令"))
                            hide_engine_warnings(warnings_label)  # FR-C-R1
                            return
                    if row.key in saving or not await ask_engine_second(row, value, False):
                        return
                    saving.add(row.key)
                    try:
                        outcome = await actions.set_config(row.key, value)
                    finally:
                        saving.discard(row.key)
                    if outcome.ok:
                        current_value[0] = outcome.result.get("new", value)
                        current.set_text(C.format_row_value(row, outcome.result.get("new", value)))
                        applies = outcome.result.get("applies")
                        message.set_text(tr("已保存：{applies}").format(applies=applies) if isinstance(applies, str) and applies
                                         else tr("已保存"))
                        saved[0] = raw
                        refresh_unsaved()
                    else:
                        message.set_text(outcome.text)
                    show_engine_warnings(warnings_label, outcome)  # 引擎模式才有这一行（N8）

                save_button = shell.utility_button(tr("保存"), save, f"btn-save-{key}",
                                                   extra_enabled=lambda: can_edit_reason() == "").props(
                    remove="flat").props("outline color=dmr-action-text")  # 次要紧凑：描边，保留 dense
                _attr(save_button, "aria-describedby", name.html_id)
                buttons.append(save_button)
                if EV.is_engine(controller.state, controller.env_hint) and row.nullable:
                    # 引擎模式的可空项：「清空」提交 null（现值置空）
                    async def clear(row=row, current=current, message=message) -> None:
                        if row.key in saving:
                            return
                        if not await ask_engine_second(row, None, True):  # 第二阶段：清空也弹确认框（WP-18）
                            return
                        saving.add(row.key)
                        try:
                            outcome = await actions.set_config(row.key, None)
                        finally:
                            saving.discard(row.key)
                        if outcome.ok:
                            current_value[0] = outcome.result.get("new")
                            current.set_text(C.format_row_value(row, outcome.result.get("new")))
                            applies = outcome.result.get("applies")
                            message.set_text(tr("已保存：{applies}").format(applies=applies)
                                             if isinstance(applies, str) and applies else tr("已保存"))
                        else:
                            message.set_text(outcome.text)
                        show_engine_warnings(warnings_label, outcome)  # N8

                    clear_button = shell.utility_button(tr(EV.CLEAR_TEXT), clear, f"btn-clear-{key}",
                                                        extra_enabled=lambda: can_edit_reason() == "").props(
                        remove="flat").props("outline color=dmr-action-text")
                    _attr(clear_button, "aria-describedby", name.html_id)
                    buttons.append(clear_button)
                unsaved = ui.label(tr(UNSAVED_TEXT)).classes("dmr-cfg-unsaved").mark(f"cfg-unsaved-{key}")  # P-14
            if engine_field_kind(row) and row.kind == "symbol_amounts":
                build_engine_amounts_extras(row, current_value)

        def refresh_unsaved() -> None:
            """输入值与当前值（或上次保存成功的输入）不同就显示「未保存」，卡片加警示左条；相同就收起。"""
            changed = comparable(row, field_value(row, field.value)) != comparable(row, field_value(row, saved[0]))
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
        dynamic.clear()
        switch = C.deploy_switch_on(controller.state)
        state["switch"] = switch
        if EV.is_engine(controller.state, controller.env_hint):
            # 引擎模式：只显示 engine_used 为真的项，「引擎」一组排最前；按当前账号的生效角色置灰
            state["role"] = EV.effective_role(controller.state)
            groups = EV.engine_config_groups(items, role=state["role"])
        else:
            groups = C.config_groups(items, deploy_switch=switch)
        for index, group in enumerate(groups):
            with container:
                heading = tr("{group}（{count}）").format(group=group.name, count=len(group.rows))
                with kit.panel(heading, marker=f"cfg-group-{index}", flush=True) as box:
                    box.root.classes("dmr-cfg-panel")
                    title = box.title.classes("dmr-cfg-group-title").props("lang=zh-CN")  # 组名是内核原文
                    title.mark(f"cfg-group-{index}-title cfg-group-title-{index}")
                    if EV.is_engine(controller.state, controller.env_hint) and group.name == EV.ENGINE_GROUP:
                        build_engine_version_line()  # 第二阶段 C-2 第 2 条：引擎分区顶部「设置版本：已写…，引擎已读…」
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
        for refresh in list(dynamic):  # 第二阶段：随 /state 变的几行
            refresh()
        if state["loaded"] and C.deploy_switch_on(controller.state) != state["switch"]:
            state["loaded"] = False  # 部署级开关变了：按新的可改状态重画
        if (state["loaded"] and EV.is_engine(controller.state, controller.env_hint)
                and EV.effective_role(controller.state) != state["role"]):
            state["loaded"] = False  # 引擎模式：当前账号的角色变了（换了账号）：按新角色重画
        if (not state["loaded"] and not state["loading"] and not controller.link.status.lost
                and shell.console.clock.now_ms() >= state["retry_ms"]):
            asyncio.ensure_future(load())

    shell.add_updater(update)

"""策略（v3，只读）：当前策略主卡、三张模型卡（m1、m2、m3）、运行控制提示、名单概况与口径说明。

版面：页头（标题、副标题、更新时间、「刷新」）→ 指标块（全部成交、净盈亏、胜率、选币名单）→「当前策略」主卡（生效模型的
名称与说明、运行控制提示；开仓闸、运行方式、抑制原因、操作锁、模型状态版本）→ 三张模型卡（宽 ≥ 1280 三列；更窄时每张占满
一行、卡内左右两栏；手机单栏）→ 名单概况 + 口径说明。

数据只来自内核现有接口（逻辑与口径在 ``strategyviews``）：
- ``/state``（本页 ``PARTS``，外壳统一拉取）：生效模型、开仓闸、运行方式、抑制原因、操作锁、模型状态版本、名单。
- ``/stats``：与统计页同一套拉取（控制器的 ``refresh_stats``），沿用控制器记住的统计范围，本页不改它；最多每 30 秒一次。
- ``/config``：经 ``actions.fetch_config``（与设置页相同），最多每 30 秒一次；只读，修改在设置页。
「刷新」立即重拉全部；失联时按钮照外壳规则禁用。
"""
from __future__ import annotations

from collections.abc import Sequence

from fastapi.responses import RedirectResponse
from nicegui import ui

from dmr_console import engineviews as EV
from dmr_console import strategyviews as S
from dmr_console.app import TITLE, ConsoleUi
from dmr_console.components import kit
from dmr_console.fmt import DASH
from dmr_console.i18n import N_, tr
from dmr_console.pages.shell import Shell, enter

PARTS = ("state",)
PAGE_TITLE = N_("策略")
SUBTITLE = N_("生效模型、按模型绩效与策略配置（只读）")
SLOW_POLL_S = 30  # 统计与配置变化慢：最多每 30 秒拉一次（「刷新」随时立即拉）
MODEL_ICONS = {"m1": "o_auto_graph", "m2": "o_back_hand", "m3": "o_psychology"}
CARD_TONES = {"active": "info", "reserved": "unknown"}  # 其余（未生效）为 neutral
VALUE_TONES = ("up", "down", "flat", "neutral", "warn", "danger", "muted")
RUN_CONTROL = N_("启动、停止与模型切换在总览的统一操作中执行")
NOTES = (
    N_("按模型绩效：统计接口按模型分组的成交；笔数、净盈亏、胜率与统计页「按模型」表的写法相同。没有该模型的分组即 0 笔；"
       "手动与无模型的成交不进任何模型卡，只计入指标块的全部合计。"),
    N_("统计范围：与统计页共用。统计页没有设时间范围时为全部成交；设了范围时，指标块下方写明所用范围。"),
    N_("关键参数：配置接口里与该模型相关的项，按内核给的先后只读展示；修改请到设置页。"),
    N_("状态：模型代码等于当前生效模型为「生效中」；模型 3 本期只预留，为「预留」；其余为「未生效」。"),
    N_("开仓闸、运行方式、抑制原因与操作锁的文字与语气，与顶部状态条的同名状态卡一致。"),
)


def register(console: ConsoleUi) -> None:
    @ui.page("/strategy", title=f"策略 · {TITLE}")
    def strategy_page():
        shell = enter(console, page="strategy", parts=PARTS)
        if isinstance(shell, RedirectResponse):
            return shell
        build(shell)
        shell.start()


# ------------------------------------------------------------------ 局部组件

def _kernel(element: ui.element, on: bool = True) -> ui.element:
    """承载内核原文的元素：标 lang=zh-CN 与 dmr-kernel-text（英文界面不把它当泄漏，读屏按中文读）。"""
    if on:
        element.classes(add="dmr-kernel-text")
        element.props["lang"] = "zh-CN"
    else:
        element.classes(remove="dmr-kernel-text")
        element.props.pop("lang", None)
    return element


def _kv(label: str, value: str, *, kernel_label: bool = False, kernel_value: bool = False, marker: str | None = None) -> ui.label:
    """一行「名称 值」：值等宽、右对齐。``kernel_*``：这一侧是内核原文。返回值标签。"""
    with ui.element("div").classes("dmr-strategy-kv"):
        name = ui.label(label).classes("dmr-strategy-kv__label")
        value_label = ui.label(value).classes("dmr-strategy-kv__value dmr-num")
        _kernel(name, kernel_label)
        _kernel(value_label, kernel_value)
        if marker:
            value_label.mark(marker)
    return value_label


def _stat(label: str, marker: str) -> ui.label:
    """模型卡里的小号统计（名称在上、数值在下）。"""
    with ui.element("div").classes("dmr-strategy-stat"):
        ui.label(label).classes("dmr-strategy-stat__label")
        return ui.label(DASH).classes("dmr-strategy-stat__value dmr-num dmr-val--neutral").mark(marker)


class _Fact:
    """主卡右侧的一格：名称、值（语气色条）、副值。"""

    def __init__(self, label: str, marker: str) -> None:
        self._tone = "neutral"
        with ui.element("div").classes("dmr-strategy-fact dmr-strategy-fact--neutral") as self.root:
            ui.label(label).classes("dmr-strategy-fact__label")
            self.value = ui.label(DASH).classes("dmr-strategy-fact__value").mark(marker)
            self.sub = ui.label("").classes("dmr-strategy-fact__sub").mark(f"{marker}-sub")
            self.sub.set_visibility(False)

    def show(self, value: str, *, tone: str = "neutral", sub: str = "") -> None:
        self.value.set_text(value)
        self.sub.set_text(sub)
        self.sub.set_visibility(bool(sub))
        if tone != self._tone:
            self.root.classes(remove=f"dmr-strategy-fact--{self._tone}", add=f"dmr-strategy-fact--{tone}")
            self._tone = tone


class _ModelCard:
    """一张模型卡：标题栏（图标、模型名、一句话说明、状态徽标）、介绍、按模型绩效、关键参数。"""

    def __init__(self, key: str) -> None:
        self.key = key
        self.status: str | None = None
        marker = f"strategy-model-{key}"
        with kit.panel(" ", icon=MODEL_ICONS.get(key), marker=marker) as self.panel:
            with ui.element("div").classes("dmr-strategy-model__grid"):
                with ui.element("div").classes("dmr-strategy-model__main"):
                    self.description = ui.label("").classes("dmr-strategy-model__desc").mark(f"{marker}-desc")
                    ui.label(tr("按模型绩效")).classes("dmr-strategy-section-label")
                    with ui.element("div").classes("dmr-strategy-stats").mark(f"{marker}-perf"):
                        self.count = _stat(tr("笔数"), f"{marker}-count")
                        self.net = _stat(tr("净盈亏"), f"{marker}-net")
                        self.win_rate = _stat(tr("胜率"), f"{marker}-winrate")
                    self.perf_note = ui.label("").classes("dmr-strategy-note").mark(f"{marker}-perf-note")
                    self.perf_note.set_visibility(False)
                with ui.element("div").classes("dmr-strategy-model__params"):
                    with ui.element("div").classes("dmr-strategy-section-head"):
                        ui.label(tr("关键参数")).classes("dmr-strategy-section-label")
                        ui.link(tr("前往设置"), "/settings").classes("dmr-more-link")
                    self.params = ui.element("div").classes("dmr-strategy-params").mark(f"{marker}-params")
            with self.panel.actions:
                self.badge = kit.badge(DASH, tone="unknown", marker=f"{marker}-status")
        self.panel.root.classes("dmr-strategy-model")

    def show(self, card: S.ModelCard) -> None:
        self.panel.set_title(card.name)
        self.panel.set_subtitle(card.tagline)
        self.description.set_text(card.description)
        self.badge.set_text(card.status_text)
        self.badge.set_tone(card.status_tone, icon=card.status_icon)
        if card.status != self.status:
            self.panel.root.classes(remove=f"dmr-strategy-model--{self.status}", add=f"dmr-strategy-model--{card.status}")
            self.panel.set_tone(CARD_TONES.get(card.status, "neutral"))
            self.status = card.status

    def show_perf(self, perf: S.Perf, *, error: str) -> None:
        self.count.set_text(perf.count)
        self.net.set_text(perf.net)
        self.net.classes(remove=" ".join(f"dmr-val--{t}" for t in VALUE_TONES), add=f"dmr-val--{perf.net_tone}")
        self.win_rate.set_text(perf.win_rate)
        note = error or ("" if not perf.loaded or perf.has_trades else tr("还没有这个模型的成交"))
        _kernel(self.perf_note, bool(error))  # 错误原因是内核原文
        self.perf_note.set_text(note)
        self.perf_note.set_visibility(bool(note))

    def show_params(self, params: Sequence[S.Param] | None, *, error: str) -> None:
        self.params.clear()
        marker = f"strategy-model-{self.key}"
        with self.params:
            if params is None:
                if error:
                    _kernel(ui.label(error).classes("dmr-reason").mark(f"{marker}-params-error"))
                else:
                    kit.skeleton(lines=3, marker=f"{marker}-params-loading")
                return
            if not params:
                kit.empty_state(tr("没有相关参数"), description=tr("内核的配置里没有与这个模型相关的项。"), icon="o_tune",
                                compact=True, marker=f"{marker}-params-empty")
            for param in params:
                _kv(param.label, param.value, kernel_label=param.kernel_label, kernel_value=param.kernel_value,
                    marker=f"{marker}-param-{param.key}")


# ------------------------------------------------------------------ 页面

def build(shell: Shell) -> None:
    controller = shell.controller
    console = shell.console
    tz = console.tz
    config_box: dict = {"items": None, "error": "", "version": 0, "attempt_ms": None}
    rendered: dict = {"state": -1, "stats": None, "config": -1, "scope": None}

    header = shell.page_header(tr(PAGE_TITLE), tr(SUBTITLE), icon="o_insights")

    async def load_config() -> None:
        config_box["attempt_ms"] = console.clock.now_ms()
        items, problem = await shell.actions.fetch_config()
        config_box.update(items=items if items is not None else config_box["items"], error=problem)
        config_box["version"] += 1

    async def refresh() -> None:
        await controller.refresh(PARTS)
        await controller.refresh_stats()
        await load_config()
        await shell._tick()  # noqa: SLF001 - 同一个外壳，拉完立刻重画

    async def poll() -> None:
        await controller.refresh_stats_if_due(max_age_s=SLOW_POLL_S)
        last = config_box["attempt_ms"]
        if last is not None and console.clock.now_ms() - last >= SLOW_POLL_S * 1000:
            await load_config()

    with header.actions:
        shell.utility_button(tr("刷新"), refresh, "btn-refresh").props("icon=o_refresh")

    with shell.body:
        with kit.kpi_grid(marker="strategy-kpis").classes("dmr-strategy-kpis"):
            t_count = kit.kpi_tile(tr("全部成交"), icon="o_receipt_long", marker="strategy-kpi-count")
            t_net = kit.kpi_tile(tr("净盈亏"), icon="o_account_balance", marker="strategy-kpi-net")
            t_win = kit.kpi_tile(tr("胜率"), icon="o_percent", marker="strategy-kpi-winrate")
            t_list = kit.kpi_tile(tr("选币名单"), icon="o_checklist", marker="strategy-kpi-list")
        with ui.element("div").classes("dmr-strategy-meta"):
            scope = ui.label("").classes("dmr-strategy-scope").mark("strategy-scope")
            errors = _kernel(ui.label("").classes("dmr-part-errors").mark("strategy-errors"))  # 「统计：…」「配置：…」，原因是内核原文
            errors.props["role"] = "status"

        with kit.panel(tr("当前策略"), icon="o_flag", marker="strategy-current") as current_panel:
            with ui.element("div").classes("dmr-strategy-current__grid"):
                with ui.element("div").classes("dmr-strategy-current__identity"):
                    with ui.element("div").classes("dmr-strategy-current__title-row"):
                        current_name = ui.label(DASH).classes("dmr-strategy-current__name").mark("strategy-current-name")
                        current_badge = kit.pill(DASH, tone="unknown", marker="strategy-current-status")
                    current_desc = ui.label("").classes("dmr-strategy-current__desc").mark("strategy-current-desc")
                    with ui.element("div").classes("dmr-strategy-callout").mark("strategy-run-control") as callout:
                        ui.icon("o_info").classes("dmr-strategy-callout__icon")
                        with ui.element("div").classes("dmr-strategy-callout__text"):
                            ui.label(tr("运行控制")).classes("dmr-strategy-callout__title")
                            ui.label(tr(RUN_CONTROL)).classes("dmr-strategy-callout__body").mark("strategy-run-control-text")
                        ui.link(tr("前往总览"), "/").classes("dmr-more-link dmr-strategy-callout__link").mark("strategy-overview-link")
                    callout.props["role"] = "note"
                with ui.element("div").classes("dmr-strategy-current__facts").mark("strategy-current-facts"):
                    f_gate = _Fact(tr("开仓闸"), "strategy-current-gate")
                    f_run = _Fact(tr("运行方式"), "strategy-current-run-mode")
                    f_sup = _Fact(tr("抑制原因"), "strategy-current-suppressions")
                    f_lock = _Fact(tr("操作锁"), "strategy-current-op-locks")
                    f_version = _Fact(tr("模型状态版本"), "strategy-current-version")
        current_panel.root.classes("dmr-strategy-current")

        engine_params: dict[str, ui.label] = {}
        if EV.is_engine(controller.state, controller.env_hint):
            # 引擎模式（§6.4 策略页）：「当前参数」——引擎实际拿到的周期、单笔金额，DMR 周期、纠错阈值（控制台常量），固定说明
            with kit.panel(tr("当前参数"), icon="o_tune", marker="strategy-engine-params"):
                for row in EV.engine_strategy_params(controller.state):
                    with ui.element("div").classes("dmr-eng-kv"):
                        ui.label(row.label).classes("dmr-eng-kv__label")
                        engine_params[row.key] = ui.label(row.text).classes("dmr-eng-kv__value").mark(
                            f"strategy-engine-param-{row.key}")

        with ui.element("div").classes("dmr-strategy-models").mark("strategy-models"):
            cards = {key: _ModelCard(key) for key in S.MODEL_KEYS}

        with ui.element("div").classes("dmr-strategy-bottom"):
            with kit.panel(tr("名单概况"), icon="o_checklist", marker="strategy-list") as list_panel:
                with ui.element("div").classes("dmr-strategy-list"):
                    list_members = _kv(tr("成员数"), DASH, marker="strategy-list-members")
                    list_until = _kv(tr("有效至"), DASH, marker="strategy-list-until")
                    list_left = _kv(tr("剩余"), DASH, marker="strategy-list-left")
                list_reason = _kernel(ui.label("").classes("dmr-reason").mark("strategy-list-reason"))
                list_reason.set_visibility(False)
                with list_panel.actions:
                    list_status = kit.badge(DASH, tone="unknown", marker="strategy-list-status")
                    ui.link(tr("前往选币名单"), "/watchlist").classes("dmr-more-link").mark("strategy-list-link")
            with kit.panel(tr("口径说明"), icon="o_rule", marker="strategy-notes"):
                with ui.element("ul").classes("dmr-strategy-notes"):
                    for index, text in enumerate(NOTES):
                        with ui.element("li"):
                            ui.label(tr(text)).mark(f"strategy-note-{index}")

    def show_list(state: object, *, full: bool = True) -> None:
        """名单概况与指标块。``full=False``：只走时钟（剩余时间），不动语气与其余文字。"""
        overview = S.list_overview(state, now_ms=console.clock.now_ms(), tz=tz)
        sub = tr("{status} · 剩余 {left}").format(status=overview.status, left=overview.left) if overview.left != DASH else overview.status
        list_left.set_text(overview.left)
        if not full:
            t_list.set_value(overview.members, sub=sub)
            return
        list_status.set_text(overview.status)
        list_status.set_tone(overview.tone)
        list_members.set_text(overview.members)
        list_until.set_text(overview.valid_until)
        list_reason.set_text(overview.reason)
        list_reason.set_visibility(bool(overview.reason))
        t_list.set_value(overview.members, sub=sub, tone=overview.tone)

    def show_engine_state() -> None:
        """引擎模式：当前策略主卡与三张模型卡的介绍换成 bit/ 的模型；「当前参数」按引擎实际拿到的设置重写。
        引擎模式的状态条没有运行方式、抑制原因几项，主卡用 ``EV.engine_current_strategy`` 对同一份 /state 算。"""
        state = controller.state if controller.loaded("state") else None
        view = EV.engine_current_strategy(state, controller.link.status, now_ms=console.clock.now_ms(),
                                          fetched_ms=controller.fetched_ms.get("state"), tz=tz, env_hint=controller.env_hint)
        current_name.set_text(view.title)
        current_desc.set_text(view.description)
        current_desc.set_visibility(bool(view.description))
        if view.key in S.MODEL_KEYS:
            _, text, tone = S.model_status(view.key, view.key)
            current_badge.set_text(text)
            current_badge.set_tone(tone, icon=S.STATUS_ICONS["active"])
        else:
            current_badge.set_text(DASH)
            current_badge.set_tone("unknown", icon="")
        f_gate.show(view.gate, tone=view.gate_tone, sub=view.gate_sub)
        f_run.show(view.run_mode, tone=view.run_mode_tone)
        f_sup.show(view.suppressions, tone=view.suppressions_tone, sub=view.suppression_names)
        f_lock.show(view.op_locks, tone=view.op_locks_tone)
        f_version.show(view.version)
        for card in EV.engine_model_cards(S.model_cards(state, None, None)):
            cards[card.key].show(card)
        for row in EV.engine_strategy_params(state):
            label = engine_params.get(row.key)
            if label is not None:
                label.set_text(row.text)
        show_list(state)

    def show_state() -> None:
        if EV.is_engine(controller.state, controller.env_hint):
            show_engine_state()
            return
        state = controller.state if controller.loaded("state") else None
        view = S.current_strategy(state, controller.status_bar())
        current_name.set_text(view.title)
        current_desc.set_text(view.description)
        current_desc.set_visibility(bool(view.description))
        if view.key in S.MODEL_KEYS:
            _, text, tone = S.model_status(view.key, view.key)
            current_badge.set_text(text)
            current_badge.set_tone(tone, icon=S.STATUS_ICONS["active"])
        else:
            current_badge.set_text(DASH)
            current_badge.set_tone("unknown", icon="")
        f_gate.show(view.gate, tone=view.gate_tone, sub=view.gate_sub)
        f_run.show(view.run_mode, tone=view.run_mode_tone)
        f_sup.show(view.suppressions, tone=view.suppressions_tone, sub=view.suppression_names)
        f_lock.show(view.op_locks, tone=view.op_locks_tone)
        f_version.show(view.version)
        for card in S.model_cards(state, None, None):
            cards[card.key].show(card)
        show_list(state)

    def show_errors() -> None:
        problems = []
        if "stats" in controller.errors:
            problems.append(tr("统计：{error}").format(error=controller.errors["stats"]))
        if config_box["error"]:
            problems.append(tr("配置：{error}").format(error=config_box["error"]))
        errors.set_text(tr("；").join(problems))
        errors.set_visibility(bool(problems))

    def show_stats() -> None:
        stats = S.model_group_stats(controller.stats) if controller.loaded("stats") else None
        problem = controller.errors.get("stats", "")
        total = S.overall_perf(stats)
        t_count.set_value(total.count, sub=tr("盈 {wins} · 亏 {losses}").format(wins=total.wins, losses=total.losses)
                          if total.loaded else "")
        t_net.set_value(total.net, value_tone=total.net_tone)
        t_win.set_value(total.win_rate, sub=tr("盈亏比 {ratio}").format(ratio=total.profit_loss_ratio) if total.loaded else "")
        error = tr("统计：{error}").format(error=problem) if problem and stats is None else ""
        for card in S.model_cards(controller.state, stats, None):
            cards[card.key].show_perf(card.perf, error=error)

    def show_config() -> None:
        items, problem = config_box["items"], config_box["error"]
        error = tr("配置：{error}").format(error=problem) if problem else ""
        for key, card in cards.items():
            card.show_params(S.model_params(items, key) if items is not None else None, error=error)

    def update() -> None:
        if rendered["state"] != controller.versions["state"]:
            rendered["state"] = controller.versions["state"]
            show_state()
        else:  # 名单剩余时间随时钟走
            show_list(controller.state if controller.loaded("state") else None, full=False)
        stats_key = (controller.versions["stats"], controller.errors.get("stats"))
        if rendered["stats"] != stats_key:
            rendered["stats"] = stats_key
            show_stats()
        text = tr("统计范围：{scope}").format(scope=S.stats_scope(controller.stats_query, tz=tz))
        if rendered["scope"] != text:
            rendered["scope"] = text
            scope.set_text(text)
        if rendered["config"] != config_box["version"]:
            rendered["config"] = config_box["version"]
            show_config()
        show_errors()

    shell.add_poller(poll)
    shell.add_updater(update)
    update()
    ui.timer(0.01, controller.refresh_stats, once=True)
    ui.timer(0.02, load_config, once=True)

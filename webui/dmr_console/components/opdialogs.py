"""统一操作的弹窗：启动、停止、部分平仓（含选仓）、平掉此仓、接管类、一键全平、模型切换。

所有逻辑（报文、版本、操作号）在 ``dmr_console.operations`` 与 ``Actions``；这里只管摆元素、收输入、把结果写成文字。
弹窗里的按钮登记在外壳的「失联即禁用」名单里；弹窗关闭时元素与名单一起清掉。口令框的值只在点击时读一次，不存、不记。
内核给的文字一律按纯文本渲染。

v3 统一框架（只改外观与结构，文字、标记、输入、步骤、确认短语、按钮语义与操作流程逐一不变）：

- 标题栏：语气图标（只是外观，aria-hidden）、标题（h2，也是对话框的可访问名称）、副标题（这个弹窗做什么；内核给的按钮
  含义原样显示并标 ``lang=zh-CN``，内核没给时用控制台自己的说明）。
- 正文：说明、输入、预览、进度与结果行；内容多时只滚正文，标题栏与按钮区始终可见。
- 底部按钮区：确认（主要 / 危险）、次要按钮、「关闭」，先后与原来相同（DOM 顺序即视觉与 Tab 顺序）。
- 宽度随内容（560px；一键全平与切换 760px），手机（< 768px）全宽、贴底。
- 一键全平与切换的预览数据改用表格呈现：将平掉 / 不在范围内 / 混合仓三张表（合约、方向、数量、原因），切换摘要为键值表；
  标题文字不变。
- 关闭后焦点回到触发按钮（P-15）：先把对话框设为关闭，这一变化单独发到浏览器，Quasar 的 QDialog 隐藏时把焦点还给打开前
  获得焦点的元素（触发按钮）；淡出结束后再删元素。不用 run_javascript。触发按钮在弹窗打开期间被重建或已禁用时，浏览器
  无法把焦点还给它（落到页面）。

图标（P-93）：确认按钮里属「主要」「危险」两级、方案列了图标的（确认启动、确认停止、确认平掉此仓、确认全部平仓、确认切换）
带前置图标；结果行旁有一个随结果样式切换的图标（成功 / 被拒 / 结果未知），中性提示与空行不显示。图标都由 Quasar 标为
aria-hidden，按钮名字与结果文字不变。

国际化（v3）：控制台自己的文字一律 ``tr``（中文下逐字节不变）；内核给的含义、原因、说明、检查项原样显示，承载它们的元素
标 ``lang=zh-CN`` 或 ``dmr-kernel-text``。「关闭」在英文目录里已是模型 3 档位的 Off，弹窗按钮另用一条源文（见 ``close_text``）。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from nicegui import ui
from nicegui.elements.mixins.text_element import TextElement

from dmr_console import labels as L
from dmr_console import operations as O
from dmr_console.actions import OpOutcome
from dmr_console.components import kit
from dmr_console.components.theme import DANGER_ICON, OPERATION_ICONS, RESULT_ICONS, with_icon
from dmr_console.i18n import ZH_CN, N_, current_locale, tr, trn
from dmr_console.pages.shell import Shell

log = logging.getLogger(__name__)

NO_STATE = N_("尚未取得内核状态，请稍后再试")
INTERNAL = N_("界面内部错误，请查看控制台日志")
RESULT_COLUMNS = [
    {"name": "symbol", "label": N_("合约"), "field": "symbol", "align": "left"},
    {"name": "side", "label": N_("方向"), "field": "side", "align": "left"},
    {"name": "result", "label": N_("结果"), "field": "result", "align": "left"},
    {"name": "detail", "label": N_("说明"), "field": "detail", "align": "left", "classes": "dmr-kernel-text"},
]
# 一键全平预览表的列（v3）：合约、方向、数量（右对齐、等宽）；「不在范围内」另有内核给的原因
PREVIEW_COLUMNS = [
    {"name": "symbol", "label": N_("合约"), "field": "symbol", "align": "left"},
    {"name": "side", "label": N_("方向"), "field": "side", "align": "left", "classes": "dmr-dlg-nowrap"},
    {"name": "qty", "label": N_("数量"), "field": "qty", "align": "right", "classes": "dmr-num", "headerClasses": "dmr-num"},
]
REASON_COLUMN = {"name": "reason", "label": N_("原因"), "field": "reason", "align": "left", "classes": "dmr-kernel-text"}
NO_RESULTS = N_("（尚无逐仓结果）")
# 内核操作状态（dmr_kernel/core/types.py OperationStatus）只有这两个表示还没结束；其余（succeeded、partial、failed、rejected、
# aborted、unknown，以及将来新增的）一律当终态：停轮询、running 置 False（P-18e）
RUNNING_STATUSES = frozenset({"accepted", "running"})
WIDE_DIALOGS = frozenset({"close-all", "switch"})  # 只影响外观：这两种弹窗用宽卡片（dmr-dialog-wide）
# 弹窗关闭后过多久删元素（秒）：Quasar 的淡出是 300ms；先只发「关闭」，QDialog 才会把焦点还给触发按钮（P-15）
DISPOSE_AFTER_S = 0.4
# 标题栏的语气图标与语气（只是外观）：按弹窗名取；主要操作用品牌色，停止与取消托管用警示，平仓类用危险，接管类用信息
HEAD_ICONS = {
    "start": OPERATION_ICONS["start"], "stop": OPERATION_ICONS["stop"], "pick-partial": OPERATION_ICONS["partial_close"],
    "partial": OPERATION_ICONS["partial_close"], "close-one": DANGER_ICON, "close-all": OPERATION_ICONS["close_all"],
    "switch": OPERATION_ICONS["switch"], "takeover": "pan_tool", "ignore": "visibility_off", "restore": "restore",
    "hand-stop": "verified_user", "cancel-takeover": "link_off",
}
HEAD_TONES = {
    "start": "brand", "stop": "warn", "pick-partial": "brand", "partial": "brand", "close-one": "danger", "close-all": "danger",
    "switch": "brand", "takeover": "info", "ignore": "info", "restore": "info", "hand-stop": "info", "cancel-takeover": "warn",
}
# 内核没给按钮含义时的说明（控制台自己的文字）
START_HINT = N_("打开开仓闸")
STOP_HINT = N_("关上开仓闸，撤掉未成交的开仓单")
PARTIAL_HINT = N_("对任何一个托管持仓部分平仓")
CLOSE_ALL_HINT = N_("默认平策略仓")
SWITCH_HINT = N_("选择目标模型 → 预览 → 选择处理方式并输入口令 → 确认。预览期间会暂停开仓信号。")
# 接管类确认按钮：中文与原来的「确认」+ 操作名逐字相同；英文各自成句
CONFIRM_LABELS = {"takeover": N_("确认接管"), "ignore": N_("确认忽略"), "restore": N_("确认恢复托管"),
                  "hand_stop_to_system": N_("确认交给系统管理止损")}
CLOSE_TEXT = "关闭"  # 弹窗底部「关闭」按钮：中文逐字不变（运行手册与端到端测试按它定位）
CLOSE_KEY = N_("关闭（弹窗按钮）")  # 源文「关闭」在英文目录里已是模型 3 档位的 Off；按钮的英文另用这一条（Dismiss）


def close_text() -> str:
    """弹窗「关闭」按钮的文字：中文下是「关闭」；其他语言查 ``CLOSE_KEY``（同一源文在目录里只能有一种译法）。"""
    return CLOSE_TEXT if current_locale() == ZH_CN else tr(CLOSE_KEY)


def _attr(element: ui.element, name: str, value: str | None) -> None:
    """设或删一个 HTML 属性（值原样写入，不经 props 字符串解析）。"""
    if value is None:
        element.props.pop(name, None)
    else:
        element.props[name] = value


def _columns(columns: list[dict]) -> list[dict]:
    """表格列定义的副本，列头按当前语言。"""
    return [dict(c, label=tr(c["label"])) for c in columns]


def result_columns() -> list[dict]:
    return _columns(RESULT_COLUMNS)


def preview_rows(items: Any, *, with_reason: bool = False) -> list[dict]:
    """一键全平预览里的一张表（纯函数）：内核给的持仓（``with_reason`` 时是 ``{"position", "reason"}``）→ 表格行。
    只取已有字段并按当前语言显示方向；数量、原因原样（原因是内核原文）。坏条目按空字段显示，不抛异常。"""
    rows: list[dict] = []
    for index, item in enumerate(items if isinstance(items, list) else []):
        entry = item if isinstance(item, Mapping) else {}
        position = entry.get("position") if with_reason else entry
        position = position if isinstance(position, Mapping) else {}
        row = {"key": str(index), "symbol": str(position.get("symbol", "")), "side": L.label_of(L.SIDE_LABELS, position.get("side")),
               "qty": str(position.get("qty", ""))}
        if with_reason:
            row["reason"] = str(entry.get("reason", ""))
        rows.append(row)
    return rows


class _Dialog:
    """一个弹窗的壳（v3 统一框架）：标题栏（语气图标、标题、副标题）、正文 ``body``、底部按钮区 ``foot``；按钮登记、
    忙碌标志、关闭清理（先关、后删，见模块说明 P-15）。"""

    def __init__(self, owner: "OpDialogs", name: str, title: str, *, on_close: Callable[[], Awaitable[None] | None] | None = None,
                 subtitle: str | None = None, kernel_subtitle: bool = False) -> None:
        self.owner = owner
        self.shell = owner.shell
        self.busy = False
        self._buttons: list[ui.button] = []
        self._on_close = on_close
        self._closed = False
        tone = HEAD_TONES.get(name, "brand")
        with self.shell.body:  # 隐藏的小容器：NiceGUI 在这里放对话框的「金丝雀」，删弹窗时连它一起删
            self._holder = ui.element("div").classes("dmr-dlg-holder")
            self._holder.set_visibility(False)
        with self._holder:
            self.dialog = ui.dialog().props("persistent").classes("dmr-dlg-root")
        with self.dialog:
            self.card = ui.card().classes(("dmr-dialog dmr-dialog-wide" if name in WIDE_DIALOGS else "dmr-dialog") + " dmr-dlg").mark(
                f"dlg-{name}")
        with self.card:
            with ui.element("div").classes(f"dmr-dlg__head dmr-dlg__head--{tone}"):
                ui.icon(HEAD_ICONS.get(name, "info")).classes(f"dmr-dlg__icon dmr-dlg__icon--{tone}")
                with ui.element("div").classes("dmr-dlg__titles"):
                    self.title = TextElement(tag="h2", text=title).classes("dmr-h2 dmr-dlg__title")
                    self.subtitle = ui.label(subtitle or "").classes("dmr-hint dmr-dlg__sub")
            self.body = ui.element("div").classes("dmr-dlg__body")
            self.foot = ui.element("div").classes("dmr-dlg__foot")
        self.subtitle.set_visibility(bool(subtitle))
        if subtitle and kernel_subtitle:
            _attr(self.subtitle, "lang", "zh-CN")  # 内核给的按钮含义：原文
        _attr(self.dialog, "aria-labelledby", self.title.html_id)  # 对话框的名字 = 标题；说明 = 副标题
        if subtitle:
            _attr(self.dialog, "aria-describedby", self.subtitle.html_id)

    def button(self, text: str, handler: Callable[[], Awaitable[None]], marker: str, *,
               ready: Callable[[], bool] = lambda: True, guard: bool = True) -> ui.button:
        """``guard=False``：只读的预览按钮，可以连点换范围（以最后一次点击的结果为准），不占「忙碌」。"""
        async def run() -> None:
            if (guard and self.busy) or self._closed:
                return
            if guard:
                self.busy = True
            try:
                await handler()
            except Exception:  # noqa: BLE001 - 一个弹窗出错不能拖垮页面
                log.exception("弹窗操作出错")
            finally:
                if guard:
                    self.busy = False

        button = self.shell.utility_button(text, run, marker, extra_enabled=lambda: not self.busy and ready())
        button.enabled = ready() and not self.shell.controller.link.status.lost  # 第一次刷新之前也不能多点
        self._buttons.append(button)
        return button

    def forget(self, buttons: list[ui.button]) -> None:
        """弹窗里一组按钮被删掉重建时（切换的预览换了目标）：从本弹窗与外壳的「失联即禁用」名单里去掉。"""
        gone = {id(b) for b in buttons}
        self._buttons = [b for b in self._buttons if id(b) not in gone]
        self.shell.forget_buttons(list(buttons))

    def close_button(self, text: str | None = None, marker: str = "dlg-close") -> ui.button:
        return ui.button(text or close_text(), on_click=self.close).props("flat no-caps").mark(marker)

    def open(self) -> None:
        self.dialog.open()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.shell.forget_buttons(self._buttons)
        self.dialog.close()  # 这一变化单独发出：QDialog 隐藏时把焦点还给触发按钮（P-15）
        asyncio.get_running_loop().call_later(DISPOSE_AFTER_S, self._dispose)
        if self._on_close is not None:
            result = self._on_close()
            if result is not None:
                asyncio.ensure_future(result)

    def _dispose(self) -> None:
        for element in (self.dialog, self._holder):
            if not element.is_deleted:
                try:
                    element.delete()
                except Exception:  # noqa: BLE001 - 页面已经关了：元素随客户端一起回收
                    log.debug("dialog already gone", exc_info=True)


def _kernel_reason(record: dict) -> str:
    """操作记录里内核写的原因原文（被拒绝时在 result.reason 或 result.message）；没有就是空串。"""
    inner = record.get("result")
    if isinstance(inner, dict):
        for key in ("reason", "message"):
            value = inner.get(key)
            if isinstance(value, str) and value:
                return value
    return ""


def _check_line(mark: str, name: str, detail: str) -> str:
    """启动自检的一行：「通过 · 名称：说明」（名称与说明是内核原文）。"""
    return tr("{mark} · {name}：{detail}").format(mark=mark, name=name, detail=detail) if detail else f"{mark} · {name}"


RESULT_CLASSES = "dmr-result-ok dmr-result-refused dmr-result-unknown"
RESULT_ICON_CLASSES = "dmr-result-icon-ok dmr-result-icon-refused dmr-result-icon-unknown"


def _tone(label: ui.label, outcome: OpOutcome | None = None, ending: Any = None) -> None:
    """结果区样式（只换类名，不改文字）：按 OpOutcome 已有字段选三种之一——unreachable 为真 → 结果未知；ok 为假 → 被拒；
    ok 为真 → 成功。``ending`` 是同一结果里已有的结局字段（平仓类的 outcome、切换的 status）：文字已据此写明 failed / unknown 时，
    样式与文字一致。``outcome`` 为 None：本地校验提示或清空，保持中性。"""
    if outcome is None:
        kind = ""
    elif outcome.unreachable:
        kind = "dmr-result-unknown"
    elif not outcome.ok or ending == "failed":
        kind = "dmr-result-refused"
    elif ending == "unknown":
        kind = "dmr-result-unknown"
    else:
        kind = "dmr-result-ok"
    label.classes(remove=RESULT_CLASSES, add=kind)
    icon = getattr(label, "dmr_result_icon", None)  # 结果行的图标（P-93，见 OpDialogs._message）：随样式换名，中性时隐藏
    if icon is not None:
        icon.classes(remove=RESULT_ICON_CLASSES, add=f"dmr-result-icon-{kind.removeprefix('dmr-result-')}" if kind else "")
        if kind:
            icon.set_name(RESULT_ICONS[kind])
        icon.set_visibility(bool(kind))


def _select(buttons: dict[str, ui.button], chosen: Any) -> None:
    """选中态（只换类名）：按弹窗里已有的变量给对应按钮加 dmr-selected，其余按钮去掉。"""
    for key, button in buttons.items():
        button.classes(add="dmr-selected" if key == chosen else "", remove="" if key == chosen else "dmr-selected")


BUTTON_LEVELS = {  # 按钮层级（§6.5.1）：Quasar 属性 + 几何线索类，只影响外观
    "primary": ("unelevated color=dmr-action text-color=dmr-on-action", ""),
    "danger": ("unelevated color=dmr-danger text-color=dmr-on-danger", "dmr-btn-danger"),
    "secondary": ("outline color=dmr-action-text", ""),
    "secondary-danger": ("outline color=dmr-danger-text", "dmr-btn-danger"),
    "secondary-warn": ("outline color=dmr-warn-text", "dmr-btn-warn"),
}


def _level(button: ui.button, level: str) -> ui.button:
    """给按钮换层级外观（只换 Quasar 属性与类名）：先去掉 utility_button 的 flat dense 与上一次的层级，再加该层级的。"""
    props, classes = BUTTON_LEVELS[level]
    button.props(remove="flat dense outline unelevated color text-color").props(props)
    button.classes(remove="dmr-btn-danger dmr-btn-warn", add=classes)
    return button


def _table(columns: list[dict], marker: str, *, no_data: str) -> ui.table:
    """弹窗里的紧凑表格：全部行（不分页）、列头按当前语言、没有行时显示 ``no_data``（不用 Quasar 自带的英文）。"""
    table = ui.table(columns=_columns(columns), rows=[], row_key="key").props("dense flat bordered wrap-cells").classes(
        "w-full dmr-dlg-table").mark(marker)
    _attr(table, "no-data-label", no_data)
    return table


def _fill(table: ui.table, rows: list[dict]) -> None:
    table.rows = rows
    table.update()


class OpDialogs:
    def __init__(self, shell: Shell) -> None:
        self.shell = shell
        self.controller = shell.controller
        self.actions = shell.controller.actions

    # ------------------------------------------------------------ 共用

    def _state(self) -> Any:
        return self.controller.state

    def _model_version(self) -> int | None:
        return O.model_version(self._state())

    def _is_live(self) -> bool:
        state = self._state()
        return isinstance(state, dict) and state.get("env") == "mainnet_live"

    @staticmethod
    def _message(marker: str) -> ui.label:
        """结果行：标签本身不变（类名、标记、纯文本）；与一个起初隐藏的图标同在一个外观容器里（P-93），图标排在标签之后。
        v3：标签是实时区域（role=status，读屏会读出结果）；可能带内核原因，所以加 ``dmr-kernel-text``。"""
        with ui.element("div").classes("dmr-result-line"):
            label = kit.kernel_text(ui.label("").classes("dmr-reason dmr-msg dmr-kernel-text").mark(marker))
            icon = ui.icon("help").classes("dmr-result-icon")
            icon.set_visibility(False)
        _attr(label, "role", "status")
        label.dmr_result_icon = icon  # _tone 按结果样式切换它
        return label

    @staticmethod
    def _fail(label: ui.label, outcome: OpOutcome) -> None:
        label.set_text(outcome.text)

    def _meaning(self, key: str) -> str:
        state = self._state()
        meanings = state.get("button_meanings") if isinstance(state, dict) else None
        text = meanings.get(key) if isinstance(meanings, dict) else None
        return text if isinstance(text, str) else ""

    def _dialog(self, name: str, title: str, key: str | None = None, hint: str | None = None, **kwargs: Any) -> _Dialog:
        """建一个弹窗；``key`` 给出时副标题是内核的按钮含义（原文），内核没给就用 ``hint``（控制台文字，按当前语言）。"""
        meaning = self._meaning(key) if key else ""
        subtitle = meaning or (tr(hint) if hint else None)
        return _Dialog(self, name, title, subtitle=subtitle, kernel_subtitle=bool(meaning), **kwargs)

    # ------------------------------------------------------------ 启动

    def open_start(self) -> None:
        version = self._model_version()
        dlg = self._dialog("start", tr(L.OPERATION_LABELS["start"]), "start", START_HINT)
        with dlg.body:
            ui.label(tr("启动前内核会逐项自检，全部通过才开闸。")).classes("dmr-hint")
            password = ui.input(tr("口令（实盘启动需要）"), password=True).props("autocomplete=off").classes("dmr-dlg-field").mark(
                "start-password")
            checks = kit.kernel_text(ui.label("").classes("dmr-checks dmr-preview dmr-kernel-text").style("white-space: pre-line")
                                     .mark("start-checks"))
            message = self._message("start-message")

        async def confirm() -> None:
            if version is None:
                _tone(message)
                message.set_text(tr(NO_STATE))
                return
            outcome = await self.actions.call("start", "/ops/start", lambda op: O.start_payload(op, version, password=password.value))
            rows = O.check_rows(outcome.result if outcome.ok else outcome.extra)
            checks.set_text("\n".join(_check_line(mark, name, detail) for mark, name, detail in rows))
            message.classes(add="dmr-refusal" if not outcome.ok else "", remove="" if not outcome.ok else "dmr-refusal")
            _tone(message, outcome)
            if outcome.ok:
                password.set_value("")
                gate = outcome.result.get("gate")
                message.set_text(tr("已启动：开仓闸已打开") if gate in (None, "running") else tr("启动请求已受理：{gate}").format(gate=gate))
            else:
                message.set_text(outcome.text)

        with dlg.foot:
            with_icon(_level(dlg.button(tr("确认启动"), confirm, "start-confirm"), "primary"), OPERATION_ICONS["start"])
            dlg.close_button()
        dlg.open()

    # ------------------------------------------------------------ 停止

    def open_stop(self) -> None:
        version = self._model_version()
        dlg = self._dialog("stop", tr(L.OPERATION_LABELS["stop"]), "stop", STOP_HINT)
        with dlg.body:
            close_all = ui.checkbox(tr("同时全部平仓（需要口令）")).mark("stop-close-all")
            password = ui.input(tr("口令"), password=True).props("autocomplete=off").classes("dmr-dlg-field").mark("stop-password")
            password.bind_visibility_from(close_all, "value")
            message = self._message("stop-message")

        async def confirm() -> None:
            if version is None:
                _tone(message)
                message.set_text(tr(NO_STATE))
                return
            wants_all = bool(close_all.value)
            outcome = await self.actions.call(
                "stop", "/ops/stop",
                lambda op: O.stop_payload(op, version, close_all=wants_all, password=password.value if wants_all else None))
            _tone(message, outcome)
            if not outcome.ok:
                message.set_text(outcome.text)
                return
            text = tr("已停止：开仓闸已关闭")
            if outcome.result.get("close_all_op_id"):
                text += tr("；已另起一键全部平仓（操作号 {op_id}）").format(op_id=outcome.result["close_all_op_id"])
            message.set_text(text)

        with dlg.foot:
            stop_button = with_icon(_level(dlg.button(tr("确认停止"), confirm, "stop-confirm"), "primary"), OPERATION_ICONS["stop"])
            dlg.close_button()
        # 外观随已有复选框切换：勾选「同时全部平仓」后为危险，取消后回到主要（只换类名与 Quasar 属性）
        close_all.on_value_change(lambda e: _level(stop_button, "danger" if e.value else "primary"))
        dlg.open()

    # ------------------------------------------------------------ 部分平仓

    def open_pick_partial(self) -> None:
        dlg = self._dialog("pick-partial", tr("部分平仓：选择持仓"), "partial_close", PARTIAL_HINT)
        positions = [p for p in (self.controller.positions or []) if isinstance(p, dict) and p.get("status") == "managed"]
        with dlg.body:
            if not positions:
                ui.label(tr("没有托管持仓")).classes("dmr-empty").mark("pick-partial-empty")
            with ui.element("div").classes("dmr-dlg-picklist"):
                for pos in positions:
                    def pick(pos=pos) -> None:
                        dlg.close()
                        self.open_partial(pos)

                    _level(ui.button(self._position_line(pos), on_click=pick).props("flat no-caps").mark(f"pick-partial-{pos.get('id')}"),
                           "secondary").props("align=left").classes("dmr-btn-block")
        with dlg.foot:
            dlg.close_button()
        dlg.open()

    @staticmethod
    def _position_line(pos: dict) -> str:
        return tr("{symbol} {side} · 数量 {qty}").format(symbol=pos.get("symbol", ""), side=L.label_of(L.SIDE_LABELS, pos.get("side")),
                                                        qty=pos.get("qty", ""))

    def open_partial(self, pos: dict) -> None:
        pid = pos.get("id")
        slot = f"partial_close:{pid}"
        dlg = _Dialog(self, "partial", tr("部分平仓 · {position}").format(position=self._position_line(pos)),
                      subtitle=tr("选择比例，先预览实际平仓数量，再确认。"))
        preview: dict[str, Any] = {"value": None}
        with dlg.body:

            async def run_preview(**kwargs: Any) -> None:
                self.actions.ids.settle(slot)  # 换了参数：之前未决的操作号不能再复用
                preview["value"] = None
                preview["seq"] = seq = preview.get("seq", 0) + 1
                outcome = await self.actions.call(f"{slot}:preview", "/ops/partial_close/preview",
                                                  lambda _: O.partial_preview_payload(pid, **kwargs), with_op_id=False)
                if preview["seq"] != seq:
                    return
                if not outcome.ok:
                    summary.set_text("")
                    _tone(message, outcome)
                    message.set_text(outcome.text)
                    return
                preview["value"] = outcome.result
                r = outcome.result
                lines = [tr("实际平仓数量：{close_qty}（持仓 {live_qty}）").format(close_qty=r.get("close_qty"), live_qty=r.get("live_qty")),
                         tr("预计剩余数量：{remaining_qty}，剩余名义金额 {remaining_notional}").format(
                             remaining_qty=r.get("remaining_qty"), remaining_notional=r.get("remaining_notional")),
                         tr("标记价 {mark_price}，最小名义金额 {min_notional}").format(mark_price=r.get("mark_price"),
                                                                                min_notional=r.get("min_notional"))]
                lines += [str(w) for w in (r.get("warnings") or [])]
                summary.set_text("\n".join(lines))
                _tone(message)
                message.set_text("")

            with ui.row().classes("dmr-dlg-choices"):
                for ratio in O.PARTIAL_RATIOS:
                    percent = int(ratio * 100)
                    _level(dlg.button(f"{percent}%", lambda ratio=ratio: run_preview(ratio=ratio), f"partial-ratio-{percent}", guard=False),
                           "secondary")
            with ui.row().classes("items-center dmr-dlg-inline"):
                custom = ui.input(tr("自定义百分比（0–100）")).props("dense").classes("dmr-dlg-custom").mark("partial-custom")

                async def go_custom() -> None:
                    ratio = O.parse_custom_percent(custom.value)
                    if ratio is None:
                        _tone(message)
                        message.set_text(tr("百分比必须大于 0 小于 100（例如 30）"))
                        return
                    await run_preview(ratio=ratio)

                _level(dlg.button(tr("预览"), go_custom, "partial-custom-go"), "secondary")
            # 预览与结果放在比例行之后、确认行之前（M-025：同一弹窗内已有元素换位置；两个标签不可聚焦，步骤不变）
            summary = kit.kernel_text(ui.label("").classes("dmr-preview dmr-kernel-text").style("white-space: pre-line")
                                      .mark("partial-preview"))
            message = self._message("partial-message")

        async def confirm() -> None:
            current = preview["value"]
            if current is None:
                _tone(message)
                message.set_text(tr("请先预览"))
                return
            outcome = await self.actions.call(slot, "/ops/partial_close/confirm", lambda op: O.partial_confirm_payload(op, current))
            _tone(message, outcome, outcome.result.get("outcome"))
            if outcome.ok:
                preview["value"] = None
                r = outcome.result
                ending = r.get("outcome") or r.get("state") or ""
                message.set_text(tr("已提交部分平仓：{result}").format(result=ending) if ending else tr("已提交部分平仓"))
                return
            if outcome.code in ("stale_version", "not_allowed"):
                preview["value"] = None  # 作废，必须重新预览
            message.set_text(outcome.text)

        with dlg.foot:
            _level(dlg.button(tr("确认部分平仓"), confirm, "partial-confirm", ready=lambda: preview["value"] is not None), "primary")
            dlg.close_button()
        dlg.open()

    # ------------------------------------------------------------ 平掉此仓

    def open_close_one(self, pos: dict) -> None:
        pid = pos.get("id")
        version = O.position_version(pos)
        dlg = _Dialog(self, "close-one", tr("平掉此仓 · {position}").format(position=self._position_line(pos)),
                      subtitle=tr("按市价平掉这个持仓的全部数量；只需确认一次，不需要口令。"))
        with dlg.body:
            message = self._message("closeone-message")

        async def confirm() -> None:
            outcome = await self.actions.call(f"close_one:{pid}", "/ops/close_one", lambda op: O.close_one_payload(op, pid, version))
            _tone(message, outcome, outcome.result.get("outcome"))
            if outcome.ok:
                message.set_text(tr("已提交平仓：{result}").format(result=outcome.result.get("outcome") or outcome.result.get("state") or ""))
            else:
                message.set_text(outcome.text)

        with dlg.foot:
            with_icon(_level(dlg.button(tr("确认平掉此仓"), confirm, "closeone-confirm"), "danger"), DANGER_ICON)
            dlg.close_button()
        dlg.open()

    # ------------------------------------------------------------ 接管类（接管、忽略、恢复托管、取消托管、交给系统管理止损）

    TAKEOVER_DIALOGS = {
        "takeover": ("takeover", N_("按接管规则登记这个仓并挂上初始止损；只在模型 2 生效时可用。")),
        "ignore": ("ignore", N_("标记为外部（已忽略）：系统只读，不会动它，有效到它归零。")),
        "restore": ("restore", N_("按成交记录找回原来的归属；查不到就登记为手动接管。")),
        "hand_stop_to_system": ("hand-stop", N_("先挂系统止损，再撤掉你自己挂的止损；之后由系统管理这个仓的止损。")),
    }
    RESULT_FIELDS = ((N_("状态 {value}"), L.POSITION_STATUS_LABELS, "status"), (N_("归属 {value}"), L.OWNERSHIP_LABELS, "ownership"),
                     (N_("保护 {value}"), L.PROTECTION_LABELS, "protection_state"))

    @classmethod
    def _result_line(cls, prefix: str, result: dict) -> str:
        parts = [prefix]
        for template, table, field in cls.RESULT_FIELDS:
            if result.get(field) is not None:
                parts.append(tr(template).format(value=L.label_of(table, result.get(field))))
        return tr("；").join(parts)

    def open_position_op(self, key: str, pos: dict) -> None:
        name, hint = self.TAKEOVER_DIALOGS[key]
        pid, version = pos.get("id"), O.position_version(pos)
        operation = tr(L.OPERATION_LABELS[key])
        dlg = _Dialog(self, name, f"{operation} · {self._position_line(pos)}", subtitle=tr(hint))
        with dlg.body:
            message = self._message(f"{name}-message")

        async def confirm() -> None:
            outcome = await self.actions.call(f"{key}:{pid}", O.TAKEOVER_PATHS[key],
                                              lambda op: O.position_op_payload(op, pid, version))
            _tone(message, outcome)
            if outcome.ok:
                message.set_text(self._result_line(tr("已完成：{operation}").format(operation=operation), outcome.result))
            else:
                message.set_text(outcome.text)

        with dlg.foot:
            _level(dlg.button(tr(CONFIRM_LABELS[key]), confirm, f"{name}-confirm"), "primary")
            dlg.close_button()
        dlg.open()

    def open_cancel_takeover(self, pos: dict) -> None:
        pid, version = pos.get("id"), O.position_version(pos)
        dlg = _Dialog(self, "cancel-takeover", tr("取消托管 · {position}").format(position=self._position_line(pos)),
                      subtitle=tr("二选一：保留止损并移交，或撤掉系统止损。两种方式之后这个仓都变成外部仓（已忽略）。"))
        with dlg.body:
            mode = ui.radio({k: tr(v) for k, v in O.CANCEL_MODE_LABELS.items()}, value="handover").mark("cancel-takeover-mode")
            message = self._message("cancel-takeover-message")

        async def confirm() -> None:
            chosen = mode.value
            outcome = await self.actions.call(f"cancel_takeover:{pid}", O.TAKEOVER_PATHS["cancel_takeover"],
                                              lambda op: O.cancel_takeover_payload(op, pid, version, chosen))
            _tone(message, outcome)
            if outcome.ok:
                message.set_text(self._result_line(tr("已取消托管"), outcome.result))
            else:
                message.set_text(outcome.text)

        with dlg.foot:
            _level(dlg.button(tr("确认取消托管"), confirm, "cancel-takeover-confirm"), "primary")
            dlg.close_button()
        dlg.open()

    # ------------------------------------------------------------ 一键全部平仓

    def open_close_all(self) -> None:
        dlg = self._dialog("close-all", tr(L.OPERATION_LABELS["close_all"]), "close_all", CLOSE_ALL_HINT)
        view: dict[str, Any] = {"preview": None, "scope": None, "op_id": None, "running": False, "timer": None}
        with dlg.body:
            ui.label(tr("先选范围并预览，再输入口令确认。外部持仓与待确认持仓永不包含。")).classes("dmr-hint")
            scope_buttons: dict[str, ui.button] = {}
            with ui.row().classes("dmr-dlg-choices"):
                for scope in O.CLOSE_ALL_SCOPES:
                    scope_buttons[scope] = _level(dlg.button(tr(O.SCOPE_LABELS[scope]), lambda scope=scope: preview(scope), f"ca-scope-{scope}",
                                                             guard=False), "secondary")
            # 预览：三段标题（文字与原来相同）各带一张表；预览之前整块不显示
            with ui.element("div").classes("dmr-dlg-preview") as preview_box:
                included = TextElement(tag="h3", text="").classes("dmr-preview dmr-dlg-preview__title").mark("ca-included")
                included_table = _table(PREVIEW_COLUMNS, "ca-included-table", no_data=tr("（无）"))
                excluded = TextElement(tag="h3", text="").classes("dmr-hint dmr-preview dmr-dlg-preview__title").mark("ca-excluded")
                excluded_table = _table([*PREVIEW_COLUMNS, REASON_COLUMN], "ca-excluded-table", no_data=tr("（无）"))
                mixed = TextElement(tag="h3", text="").classes("dmr-warn-text dmr-preview dmr-dlg-preview__title").mark("ca-mixed")
                mixed_table = _table(PREVIEW_COLUMNS, "ca-mixed-table", no_data=tr("（无）"))
            preview_box.set_visibility(False)
            password = ui.input(tr("口令"), password=True).props("autocomplete=off").classes("dmr-dlg-field").mark("ca-password")
            progress = kit.kernel_text(ui.label("").classes("dmr-progress dmr-kernel-text").mark("ca-progress"))
            table = _table(RESULT_COLUMNS, "ca-results", no_data=tr(NO_RESULTS))
            table.row_key = "symbol"
            table.set_visibility(False)  # 逐仓结果表：确认之后才出现
            message = self._message("ca-message")

        async def preview(scope: str) -> None:
            view["seq"] = seq = view.get("seq", 0) + 1
            outcome = await self.actions.call("close_all.preview", "/ops/close_all/preview",
                                              lambda _: O.close_all_preview_payload(scope), with_op_id=False)
            if view["seq"] != seq:
                return  # 已经点了别的范围：以最后一次为准
            if not outcome.ok:
                view["preview"] = None
                _tone(message, outcome)
                message.set_text(outcome.text)
                return
            data = O.close_all_view(outcome.result)
            view.update(preview=data, scope=scope)
            _select(scope_buttons, view["scope"])
            raw = outcome.result if isinstance(outcome.result, Mapping) else {}
            included.set_text(tr("将平掉（{n}）：").format(n=len(data.included)))
            _fill(included_table, preview_rows(raw.get("included")))
            excluded.set_text(tr("不在范围内（{n}）：").format(n=len(data.excluded)))
            _fill(excluded_table, preview_rows(raw.get("excluded"), with_reason=True))
            mixed.set_text(tr("其中混合仓（单独标出）：") if data.mixed else "")
            _fill(mixed_table, preview_rows(raw.get("mixed_included")))
            mixed.set_visibility(bool(data.mixed))
            mixed_table.set_visibility(bool(data.mixed))
            preview_box.set_visibility(True)
            _tone(message)
            message.set_text("")

        def show_rows(items: Any) -> None:
            rows = O.per_position_rows(items)
            for i, row in enumerate(rows):
                row["key"] = f"{row['symbol']}-{row['side']}-{i}"
            table.rows = rows
            table.row_key = "key"
            table.update()

        async def poll() -> None:
            if not view["running"] or view["op_id"] is None:
                return
            outcome = await self.actions.operation(view["op_id"])
            if not outcome.ok:
                progress.set_text(tr("查询进度失败：{error}").format(error=outcome.text))
                return
            items = outcome.result.get("per_position")
            show_rows(items)
            total = len(view["preview"].included) if view["preview"] else 0
            done = len(items) if isinstance(items, list) else 0
            if outcome.status in RUNNING_STATUSES:
                progress.set_text(tr("进行中：已有结果 {done} / {total}").format(done=done, total=total))
            elif outcome.status == "partial":
                finish(trn("部分完成：逐仓结果共 {n} 条，未全部平掉，请到持仓页核对", done).format(n=done))
            elif outcome.status == "rejected":
                finish(tr("被拒绝：{reason}").format(reason=_kernel_reason(outcome.result)))
            elif outcome.status in ("unknown", ""):  # 没给状态也按结果未知收尾，不再无限轮询
                finish(tr("结果未知：请到持仓页与操作日志核对"))
            else:
                finish(trn("完成：{status}，逐仓结果共 {n} 条", done).format(status=outcome.status, n=done))

        def finish(text: str) -> None:
            view["running"] = False
            if view["timer"] is not None:
                view["timer"].cancel()
            progress.set_text(text)

        async def confirm() -> None:
            data = view["preview"]
            if data is None:
                _tone(message)
                message.set_text(tr("请先选择范围并预览"))
                return
            version = data.model_version if data.model_version is not None else self._model_version()
            outcome = await self.actions.call("close_all", "/ops/close_all/confirm",
                                              lambda op: O.close_all_confirm_payload(op, version, view["scope"], password.value))
            if not outcome.ok:
                _tone(message, outcome)
                message.set_text(outcome.text)
                return
            password.set_value("")
            _tone(message)
            message.set_text("")
            table.set_visibility(True)
            view["op_id"] = outcome.op_id
            items = outcome.result.get("per_position")
            if outcome.result.get("status") == "running" or outcome.status == "running":
                view["running"] = True
                progress.set_text(tr("进行中：已提交，等待逐仓结果"))
                view["timer"] = ui.timer(self.shell.console.config.tick_s, poll)
            else:
                show_rows(items)
                finish(tr("完成：{status}").format(status=outcome.status or outcome.result.get("status", "")))

        async def abort() -> None:
            if view["op_id"] is None:
                return
            outcome = await self.actions.call("abort", "/ops/abort", lambda op: O.abort_payload(op, view["op_id"]))
            _tone(message, outcome)
            message.set_text(tr("已请求中止：不再发新单，操作锁释放，模型回到已停止") if outcome.ok else outcome.text)

        with dlg.foot:
            with_icon(_level(dlg.button(tr("确认全部平仓"), confirm, "ca-confirm",
                                        ready=lambda: view["preview"] is not None and bool(password.value) and not view["running"]),
                             "danger"), DANGER_ICON)
            _level(dlg.button(tr("中止"), abort, "ca-abort", ready=lambda: bool(view["running"])), "secondary-warn")
            dlg.close_button()
        dlg._on_close = lambda: finish_on_close(view)
        dlg.open()

    # ------------------------------------------------------------ 模型切换

    def open_switch(self) -> None:
        state = {"preview": None, "mode": None, "target": None, "running": False, "op_id": None, "timer": None, "done": False}

        async def cancel_preview() -> None:
            if state["preview"] is not None and not state["done"]:
                state["preview"] = None
                await self.actions.call("switch.cancel", "/ops/switch/cancel", O.switch_cancel_payload)

        dlg = _Dialog(self, "switch", tr(L.OPERATION_LABELS["switch"]), on_close=lambda: (finish_on_close(state), cancel_preview())[1],
                      subtitle=tr(SWITCH_HINT))
        target_buttons: dict[str, ui.button] = {}
        mode_buttons: dict[str, ui.button] = {}
        stage_buttons: list[ui.button] = []
        with dlg.body:
            kernel = self._state()
            model = kernel.get("model") if isinstance(kernel, dict) else None
            active = model.get("active") if isinstance(model, dict) else None  # 当前生效模型：与状态条读的是同一字段
            with ui.row().classes("dmr-dlg-choices"):
                for target in O.SWITCH_TARGETS:
                    target_buttons[target] = _level(dlg.button(L.label_of(L.MODEL_LABELS, target), lambda t=target: preview(t),
                                                               f"sw-target-{target}"), "secondary")
                    if target == active:  # 只加外观类：仍可点、不禁用不隐藏，可否切换仍由内核判定（K-11）
                        target_buttons[target].classes("dmr-opt-current-model")
            stage = ui.column().classes("w-full gap-2 dmr-dlg-stage")
            message = self._message("sw-message")
        with dlg.foot:
            foot_stage = ui.element("div").classes("dmr-dlg__foot-group")  # 预览之后才有「确认切换」「取消切换」
            dlg.close_button()

        async def preview(target: str) -> None:
            outcome = await self.actions.call("switch.preview", "/ops/switch/preview", lambda op: O.switch_preview_payload(op, target))
            if not outcome.ok:
                _tone(message, outcome)
                message.set_text(outcome.text)
                return
            data = O.switch_view(outcome.result, target=target)
            state.update(preview=data, target=target, mode=None)
            _select(target_buttons, state["target"])
            _tone(message)
            message.set_text("")
            build_stage(data)

        def build_stage(data: O.SwitchView) -> None:
            dlg.forget(stage_buttons)  # 换了目标：上一次预览的按钮整组删掉重建
            stage_buttons.clear()
            stage.clear()
            foot_stage.clear()
            mode_buttons.clear()
            with stage:
                # 预览摘要：键值表（文字与原来逐行相同）；内核给的说明原样列在下面
                kit.definition_list([("target", tr("目标："), L.label_of(L.MODEL_LABELS, data.target)),
                                     ("counts", tr("各归属持仓数："), data.counts_text),
                                     ("orders", tr("未完成订单："), tr("{n} 个").format(n=data.open_orders))],
                                    columns=1, marker="sw-summary").root.classes("dmr-dlg-summary")
                if data.notes:
                    notes = ui.label("\n".join(data.notes)).classes("dmr-hint dmr-dlg-notes").style("white-space: pre-line").mark("sw-notes")
                    _attr(notes, "lang", "zh-CN")
                with ui.row().classes("dmr-dlg-choices"):
                    for mode in O.SWITCH_MODES:
                        mode_buttons[mode] = _level(dlg.button(tr(O.MODE_LABELS[mode]), lambda m=mode: choose(m), f"sw-mode-{mode}"),
                                                    "secondary-danger" if mode == "close_all_first" else "secondary")
                        stage_buttons.append(mode_buttons[mode])
                chosen = ui.label(tr("请选择处理方式")).classes("dmr-hint").mark("sw-mode-label")
                state["chosen_label"] = chosen
                password = ui.input(tr("口令"), password=True).props("autocomplete=off").classes("dmr-dlg-field").mark("sw-password")
                state["password"] = password
                progress = kit.kernel_text(ui.label("").classes("dmr-progress dmr-kernel-text").mark("sw-progress"))
                state["progress"] = progress
            with foot_stage:
                confirm_button = with_icon(_level(dlg.button(tr("确认切换"), confirm, "sw-confirm",
                                                             ready=lambda: state["mode"] is not None and bool(password.value)
                                                             and not state["running"] and not state["done"]),
                                                  "primary"), OPERATION_ICONS["switch"])
                cancel_button = _level(dlg.button(tr("取消切换"), cancel, "sw-cancel", ready=lambda: not state["running"]), "secondary")
                stage_buttons.extend((confirm_button, cancel_button))

        async def choose(mode: str) -> None:
            state["mode"] = mode
            _select(mode_buttons, state["mode"])
            state["chosen_label"].set_text(tr("已选择：{mode}").format(mode=tr(O.MODE_LABELS[mode])))

        async def cancel() -> None:
            await cancel_preview()
            dlg.close()

        def describe(result: dict) -> str:
            active = result.get("active_model")
            if result.get("status") == "failed":
                where = tr("（{model}）").format(model=L.label_of(L.MODEL_LABELS, active)) if active else ""
                return tr("切换失败，留在旧模型{where}：{reason}").format(where=where, reason=result.get("reason", ""))
            return tr("已切换到 {model}；开仓闸为已停止，需要时请重新启动").format(model=L.label_of(L.MODEL_LABELS, active))

        async def poll() -> None:
            if not state["running"] or state["op_id"] is None:
                return
            outcome = await self.actions.operation(state["op_id"])
            if outcome.ok and outcome.status not in RUNNING_STATUSES:
                state["running"] = False
                state["done"] = True
                if state["timer"] is not None:
                    state["timer"].cancel()
                result = outcome.result.get("result") if isinstance(outcome.result.get("result"), dict) else outcome.result
                if outcome.status == "rejected":
                    _tone(message, outcome, "failed")
                    message.set_text(tr("切换被拒绝：{reason}").format(reason=_kernel_reason(outcome.result)))
                elif outcome.status in ("unknown", ""):
                    _tone(message, outcome, "unknown")
                    message.set_text(tr("切换结果未知：请到持仓页与操作日志核对"))
                else:
                    _tone(message, outcome, result.get("status"))
                    message.set_text(describe(result))
            elif not outcome.ok:
                state["progress"].set_text(tr("查询进度失败：{error}").format(error=outcome.text))

        async def confirm() -> None:
            data = state["preview"]
            if data is None or state["mode"] is None:
                return
            version = data.model_version if data.model_version is not None else self._model_version()
            outcome = await self.actions.call("switch.confirm", "/ops/switch/confirm",
                                              lambda op: O.switch_confirm_payload(op, version, state["mode"], state["password"].value))
            if not outcome.ok:
                _tone(message, outcome)
                message.set_text(outcome.text)
                return
            state["password"].set_value("")
            if outcome.result.get("status") == "running":
                state.update(running=True, op_id=outcome.op_id)
                state["progress"].set_text(tr("切换进行中：先全部平仓，再停旧模型"))
                state["timer"] = ui.timer(self.shell.console.config.tick_s, poll)
            else:
                state["done"] = True
                _tone(message, outcome, outcome.result.get("status"))
                message.set_text(describe(outcome.result))

        dlg.open()


def finish_on_close(view: dict) -> None:
    """弹窗关闭时停掉进度定时器。"""
    timer = view.get("timer")
    if timer is not None:
        timer.cancel()
        view["timer"] = None
    view["running"] = False

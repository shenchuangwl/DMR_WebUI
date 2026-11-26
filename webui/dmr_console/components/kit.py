"""v3 组件库（界面模块）：页面统一用这里的组件搭版面，样式全部来自 ``theme.py`` 的 ``--dmr-*`` 令牌与 ``dmr-`` 类名。

约定（W2 页面照用）：

- 每个组件函数在「当前所在的容器」里建元素（与 ``ui.label`` 相同），返回一个句柄。句柄上有 ``root``（根元素）与可更新的
  部分（``set_value``、``set_tone``、``set_text`` ……），页面在定时刷新里只调这些方法，不重建元素。
- ``marker``：给根元素加的测试标记（``.mark``）；子元素在其后加后缀（例如 ``<marker>-value``），便于测试定位。
- 文字参数都是**已经翻译好的**字符串（页面里写 ``tr("…")``），组件自己的固定文字在这里用 ``tr`` 翻译。
- 语气（tone）：``neutral / brand / ok / info / warn / danger / unknown``；数值语气另有 ``up / down / flat``（涨跌色，随
  涨跌色习惯互换）。不认识的取值一律按 ``neutral``，不会抛异常。
- 可访问性：组件自带角色与名字（页头是 h1，面板是 section + h2，度量条是 meter，空态与骨架是 status，分段选择是
  group + aria-pressed，分区标签是 tablist）。图标一律 aria-hidden（Quasar 的 q-icon 默认如此），名字来自文字。
  注意：Playwright 的页面级 ``get_by_label`` 按子串匹配 aria-label，回归测试在 K 线页用 ``get_by_label("合约")``、在弹窗里用
  ``get_by_label("口令")``；带 aria-label 的组件（meter、segmented、section_tabs）的名字不要含这些词（指标块不设 aria-label）。
- 按钮：组件里需要按钮时（``segmented``）接受 ``button_factory``，在外壳页面里传 ``shell.utility_button``，这样失联时
  这些按钮与全部按钮一起禁用（既有规则）。

本模块不导入外壳，不读写任何偏好，不碰内核数据。
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from typing import Any

from nicegui import ui
from nicegui.elements.mixins.text_element import TextElement

from dmr_console.i18n import tr

TONES = ("neutral", "brand", "ok", "info", "warn", "danger", "unknown")
VALUE_TONES = ("neutral", "up", "down", "flat", "warn", "danger", "muted")
DASH = "—"
# 状态点与徽标的默认图标（Material Icons 连字名，随 NiceGUI 本地字体；不从网络取）
TONE_ICONS = {"ok": "check_circle", "info": "info", "warn": "warning", "danger": "report", "unknown": "help",
              "brand": "radio_button_checked", "neutral": "radio_button_unchecked"}
METER_WARN_AT = Decimal("0.7")
METER_DANGER_AT = Decimal("0.9")

ButtonFactory = Callable[[str, Callable[[], Any], str], Any]  # 返回 ui.button（文字, 回调, 标记）


def tone_of(tone: object, allowed: Sequence[str] = TONES, default: str = "neutral") -> str:
    """规范化语气：不认识的一律按 default。"""
    return tone if isinstance(tone, str) and tone in allowed else default


def _swap_tone(element: ui.element, prefix: str, old: str, new: str) -> None:
    if old != new:
        element.classes(remove=f"{prefix}{old}", add=f"{prefix}{new}")


def _mark(element: ui.element, marker: str | None, suffix: str = "") -> None:
    if marker:
        element.mark(f"{marker}{suffix}")


def _attr(element: ui.element, name: str, value: str | None) -> None:
    """设或删一个 HTML 属性。值原样写入（不经 props 字符串解析，含空格、引号的文字也安全）。"""
    if value is None:
        element.props.pop(name, None)
    else:
        element.props[name] = value


# ------------------------------------------------------------------ 内核原文的语言标注（WCAG 3.1.2）

KERNEL_TEXT_CLASS = "dmr-kernel-text"
KERNEL_LANG = "zh-CN"
_HAN = re.compile("[　-〿㐀-䶿一-鿿＀-￯]")  # 汉字与全角标点


def kernel_lang(text: object) -> str | None:
    """承载内核原文的元素该标的 lang：文字里有汉字（内核自由文本是中文）→ ``zh-CN``；没有汉字（只有控制台自己的英文提示、
    数字、合约代码）或为空 → None，随页面语言。中文界面下页面本来就是 zh-CN，标不标结果一样。"""
    return KERNEL_LANG if isinstance(text, str) and _HAN.search(text) else None


def kernel_text(element: ui.element) -> ui.element:
    """标注承载内核原文的元素：加 ``dmr-kernel-text`` 类，并标 ``lang``（英文界面里读屏按中文读内核原文）。

    文字元素（标签、面板标题与副标题、指标块说明……）的 lang 跟着文字走（``kernel_lang``）：同一元素有时显示内核原因、
    有时显示控制台自己的英文提示（例如「已提交部分平仓：closed」），英文不会被误标成中文。做法是接上 NiceGUI 每次写入文字
    都会经过的 ``_text_to_model_text``（建元素时也走一次），之后 ``set_text`` 照常用。容器元素（里面是按钮等）固定标 zh-CN。"""
    element.classes(add=KERNEL_TEXT_CLASS)
    if isinstance(element, TextElement):
        write = element._text_to_model_text  # pylint: disable=protected-access

        def follow(text: str) -> None:
            write(text)
            _attr(element, "lang", kernel_lang(text))

        element._text_to_model_text = follow  # type: ignore[method-assign]  # pylint: disable=protected-access
        follow(element.text)
    else:
        _attr(element, "lang", KERNEL_LANG)
    return element


# ------------------------------------------------------------------ 页头

class PageHeader:
    """页头：标题（h1）、副标题、更新时间（外壳维护「更新于 N 秒前」）、右侧操作区。

    ``with header.actions:`` 往右侧放按钮；``set_updated(text, stale=…)`` 由外壳调用，过期时转琥珀色。"""

    def __init__(self, title: str, subtitle: str | None = None, *, icon: str | None = None, marker: str | None = None) -> None:
        with ui.element("div").classes("dmr-page-head") as self.root:
            with ui.element("div").classes("dmr-page-head__main"):
                if icon:
                    ui.icon(icon).classes("dmr-page-head__icon")
                with ui.element("div").classes("dmr-page-head__text"):
                    self.title = TextElement(tag="h1", text=title).classes("dmr-page-head__title")
                    self.subtitle = ui.label(subtitle or "").classes("dmr-page-head__sub")
                    self.subtitle.set_visibility(bool(subtitle))
            with ui.element("div").classes("dmr-page-head__side"):
                self.updated = ui.label("").classes("dmr-fresh")
                self.updated.set_visibility(False)
                self.actions = ui.element("div").classes("dmr-page-head__actions")
        _mark(self.root, marker)
        _mark(self.title, marker, "-title")
        _mark(self.subtitle, marker, "-sub")
        _mark(self.updated, marker, "-updated")
        self._stale = False

    def set_title(self, text: str) -> None:
        self.title.set_text(text)

    def set_subtitle(self, text: str | None) -> None:
        self.subtitle.set_text(text or "")
        self.subtitle.set_visibility(bool(text))

    def set_updated(self, text: str | None, *, stale: bool = False) -> None:
        """新鲜度文字（例如「更新于 3 秒前」）；``stale`` 为真时转琥珀色（外壳按 3 个拉取周期判定）。空文字即隐藏。"""
        self.updated.set_text(text or "")
        self.updated.set_visibility(bool(text))
        if stale != self._stale:
            self._stale = stale
            if stale:
                self.updated.classes(add="dmr-fresh-stale")
            else:
                self.updated.classes(remove="dmr-fresh-stale")

    @property
    def stale(self) -> bool:
        return self._stale


def page_header(title: str, subtitle: str | None = None, *, icon: str | None = None, marker: str | None = None) -> PageHeader:
    return PageHeader(title, subtitle, icon=icon, marker=marker)


# ------------------------------------------------------------------ 指标块

def kpi_grid(*, marker: str | None = None, dense: bool = False) -> ui.element:
    """指标块容器：按宽度自适应 4 / 3 / 2 / 1 列（与方案 §5 一致）。``with kit.kpi_grid(): kit.kpi_tile(...)``。"""
    grid = ui.element("div").classes("dmr-kpi-grid" + (" dmr-kpi-grid--dense" if dense else ""))
    _mark(grid, marker)
    return grid


class KpiTile:
    """指标块：标签、主值（等宽数字）、副值、说明。主值语气 ``neutral/up/down/flat/warn/danger/muted``；
    整块语气（左侧色条）``neutral/ok/info/warn/danger/unknown``。"""

    def __init__(self, label: str, value: str = DASH, *, sub: str | None = None, tone: str = "neutral",
                 value_tone: str = "neutral", hint: str | None = None, icon: str | None = None, marker: str | None = None) -> None:
        self._tone = tone_of(tone)
        self._value_tone = tone_of(value_tone, VALUE_TONES)
        with ui.element("div").classes(f"dmr-kpi dmr-kpi--{self._tone}") as self.root:
            with ui.element("div").classes("dmr-kpi__head"):
                if icon:
                    ui.icon(icon).classes("dmr-kpi__icon")
                self.label = ui.label(label).classes("dmr-kpi__label")
            self.value = ui.label(value).classes(f"dmr-kpi__value dmr-num dmr-val--{self._value_tone}")
            self.sub = ui.label(sub or "").classes("dmr-kpi__sub dmr-num")
            self.sub.set_visibility(bool(sub))
            self.hint = ui.label(hint or "").classes("dmr-kpi__hint")
            self.hint.set_visibility(bool(hint))
        _mark(self.root, marker)
        _mark(self.value, marker, "-value")
        _mark(self.sub, marker, "-sub")
        _mark(self.hint, marker, "-hint")

    def set_value(self, value: str, *, sub: str | None = None, value_tone: str | None = None, tone: str | None = None) -> None:
        self.value.set_text(value)
        if sub is not None:
            self.sub.set_text(sub)
            self.sub.set_visibility(bool(sub))
        if value_tone is not None:
            self.set_value_tone(value_tone)
        if tone is not None:
            self.set_tone(tone)

    def set_tone(self, tone: str) -> None:
        new = tone_of(tone)
        _swap_tone(self.root, "dmr-kpi--", self._tone, new)
        self._tone = new

    def set_value_tone(self, tone: str) -> None:
        new = tone_of(tone, VALUE_TONES)
        _swap_tone(self.value, "dmr-val--", self._value_tone, new)
        self._value_tone = new

    def set_hint(self, text: str | None) -> None:
        self.hint.set_text(text or "")
        self.hint.set_visibility(bool(text))

    @property
    def tone(self) -> str:
        return self._tone


def kpi_tile(label: str, value: str = DASH, *, sub: str | None = None, tone: str = "neutral", value_tone: str = "neutral",
             hint: str | None = None, icon: str | None = None, marker: str | None = None) -> KpiTile:
    return KpiTile(label, value, sub=sub, tone=tone, value_tone=value_tone, hint=hint, icon=icon, marker=marker)


# ------------------------------------------------------------------ 面板

class Panel:
    """带标题栏的卡片：``root``、``head``（标题栏）、``title``、``subtitle``、``actions``（标题栏右侧）、``body``（正文）。"""

    def __init__(self, title: str | None, *, subtitle: str | None = None, icon: str | None = None, marker: str | None = None,
                 flush: bool = False, tone: str = "neutral") -> None:
        self._tone = tone_of(tone)
        with ui.element("section").classes(f"dmr-panel dmr-panel--{self._tone}" + (" dmr-panel--flush" if flush else "")) as self.root:
            with ui.element("div").classes("dmr-panel__head") as self.head:
                with ui.element("div").classes("dmr-panel__heading"):
                    if icon:
                        ui.icon(icon).classes("dmr-panel__icon")
                    self.title = TextElement(tag="h2", text=title or "").classes("dmr-panel__title")
                    self.subtitle = ui.label(subtitle or "").classes("dmr-panel__sub")
                    self.subtitle.set_visibility(bool(subtitle))
                self.actions = ui.element("div").classes("dmr-panel__actions")
            self.body = ui.element("div").classes("dmr-panel__body")
        self.head.set_visibility(bool(title))
        if title:
            _attr(self.root, "aria-labelledby", self.title.html_id)
        _mark(self.root, marker)
        _mark(self.title, marker, "-title")
        _mark(self.body, marker, "-body")

    def set_title(self, text: str) -> None:
        self.title.set_text(text)
        self.head.set_visibility(bool(text))

    def set_subtitle(self, text: str | None) -> None:
        self.subtitle.set_text(text or "")
        self.subtitle.set_visibility(bool(text))

    def set_tone(self, tone: str) -> None:
        new = tone_of(tone)
        _swap_tone(self.root, "dmr-panel--", self._tone, new)
        self._tone = new


@contextmanager
def panel(title: str | None = None, *, subtitle: str | None = None, icon: str | None = None, marker: str | None = None,
          flush: bool = False, tone: str = "neutral") -> Iterator[Panel]:
    """``with kit.panel(tr("持仓")) as p:`` —— 块内建的元素进正文；``with p.actions:`` 往标题栏右侧放按钮。
    ``flush=True``：正文不留内边距（放整张表格）。``tone``：左侧色条（warn / danger 等）。"""
    box = Panel(title, subtitle=subtitle, icon=icon, marker=marker, flush=flush, tone=tone)
    with box.body:
        yield box


# ------------------------------------------------------------------ 徽标、胶囊、状态点

class Badge:
    def __init__(self, text: str, *, tone: str = "neutral", icon: str | None = None, marker: str | None = None,
                 shape: str = "badge") -> None:
        self._tone = tone_of(tone)
        with ui.element("span").classes(f"dmr-{shape} dmr-{shape}--{self._tone}") as self.root:
            self.icon = ui.icon(icon or "").classes(f"dmr-{shape}__icon")
            self.icon.set_visibility(bool(icon))
            self.label = TextElement(tag="span", text=text).classes(f"dmr-{shape}__text")
        self._shape = shape
        _mark(self.root, marker)
        _mark(self.label, marker, "-text")

    def set_text(self, text: str) -> None:
        self.label.set_text(text)

    def set_tone(self, tone: str, *, icon: str | None = None) -> None:
        new = tone_of(tone)
        _swap_tone(self.root, f"dmr-{self._shape}--", self._tone, new)
        self._tone = new
        if icon is not None:
            self.icon.set_name(icon)
            self.icon.set_visibility(bool(icon))

    @property
    def tone(self) -> str:
        return self._tone


def badge(text: str, *, tone: str = "neutral", icon: str | None = None, marker: str | None = None) -> Badge:
    """小号方角徽标（表格里的状态、计数）。"""
    return Badge(text, tone=tone, icon=icon, marker=marker, shape="badge")


def pill(text: str, *, tone: str = "neutral", icon: str | None = None, marker: str | None = None) -> Badge:
    """圆角胶囊（顶栏、页头里的状态）。"""
    return Badge(text, tone=tone, icon=icon, marker=marker, shape="pill")


class StatusDot:
    """状态点：一个带语气的圆点 + 文字。``label_hidden=True`` 时文字只在视觉上隐藏（仍是可访问名称）。"""

    def __init__(self, tone: str = "unknown", *, label: str = "", label_hidden: bool = False, marker: str | None = None) -> None:
        self._tone = tone_of(tone)
        with ui.element("span").classes(f"dmr-dot dmr-dot--{self._tone}" + (" dmr-dot--bare" if label_hidden else "")) as self.root:
            self.dot = ui.element("span").classes("dmr-dot__mark")
            _attr(self.dot, "aria-hidden", "true")
            self.label = TextElement(tag="span", text=label).classes("dmr-dot__label" + (" dmr-sr-only" if label_hidden else ""))
        _mark(self.root, marker)
        _mark(self.label, marker, "-label")

    def set(self, tone: str, label: str | None = None) -> None:
        new = tone_of(tone)
        _swap_tone(self.root, "dmr-dot--", self._tone, new)
        self._tone = new
        if label is not None:
            self.label.set_text(label)

    @property
    def tone(self) -> str:
        return self._tone


def status_dot(tone: str = "unknown", *, label: str = "", label_hidden: bool = False, marker: str | None = None) -> StatusDot:
    return StatusDot(tone, label=label, label_hidden=label_hidden, marker=marker)


# ------------------------------------------------------------------ 度量条

def _decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def meter_ratio(used: Any, limit: Any) -> Decimal | None:
    """已用 / 上限（Decimal，夹在 0 到 1 之间）。上限缺失、不是正数或已用无法解析时返回 None。"""
    u, cap = _decimal(used), _decimal(limit)
    if u is None or cap is None or cap <= 0:
        return None
    return min(max(u / cap, Decimal(0)), Decimal(1))


def meter_tone(ratio: Decimal | None, *, warn_at: Decimal = METER_WARN_AT, danger_at: Decimal = METER_DANGER_AT) -> str:
    if ratio is None:
        return "unknown"
    if ratio >= danger_at:
        return "danger"
    if ratio >= warn_at:
        return "warn"
    return "ok"


class Meter:
    """余量条：标签、右侧数值文字、一条按「已用 / 上限」填充的条；语气按比例（≥ 0.7 警示，≥ 0.9 危险）。
    角色 meter，``aria-valuenow`` 为百分比，``aria-valuetext`` 为数值文字。"""

    def __init__(self, label: str, *, used: Any = None, limit: Any = None, text: str | None = None,
                 warn_at: Decimal = METER_WARN_AT, danger_at: Decimal = METER_DANGER_AT, marker: str | None = None) -> None:
        self._warn_at, self._danger_at = warn_at, danger_at
        self._tone = "unknown"
        with ui.element("div").classes("dmr-meter dmr-meter--unknown") as self.root:
            with ui.element("div").classes("dmr-meter__head"):
                self.label = ui.label(label).classes("dmr-meter__label")
                self.value = ui.label("").classes("dmr-meter__value dmr-num")
            with ui.element("div").classes("dmr-meter__track") as self.track:
                self.fill = ui.element("div").classes("dmr-meter__fill")
        _attr(self.root, "role", "meter")
        _attr(self.root, "aria-label", label)
        _attr(self.root, "aria-valuemin", "0")
        _attr(self.root, "aria-valuemax", "100")
        _attr(self.track, "aria-hidden", "true")
        _mark(self.root, marker)
        _mark(self.value, marker, "-value")
        self.set(used, limit, text=text)

    def set(self, used: Any, limit: Any, *, text: str | None = None) -> None:
        ratio = meter_ratio(used, limit)
        tone = meter_tone(ratio, warn_at=self._warn_at, danger_at=self._danger_at)
        _swap_tone(self.root, "dmr-meter--", self._tone, tone)
        self._tone = tone
        percent = None if ratio is None else int((ratio * 100).to_integral_value())
        self.fill.style(f"width: {0 if percent is None else percent}%")
        self.value.set_text(text if text is not None else DASH)
        _attr(self.root, "aria-valuenow", None if percent is None else str(percent))
        _attr(self.root, "aria-valuetext", text if text else None)

    @property
    def tone(self) -> str:
        return self._tone


def meter(label: str, *, used: Any = None, limit: Any = None, text: str | None = None, warn_at: Decimal = METER_WARN_AT,
          danger_at: Decimal = METER_DANGER_AT, marker: str | None = None) -> Meter:
    return Meter(label, used=used, limit=limit, text=text, warn_at=warn_at, danger_at=danger_at, marker=marker)


# ------------------------------------------------------------------ 空态与骨架

class EmptyState:
    """空态：图标、标题、说明（说明「为什么是空的」）。角色 status，出现时读屏会读出标题。"""

    def __init__(self, title: str, *, description: str | None = None, icon: str = "inbox", marker: str | None = None,
                 compact: bool = False) -> None:
        with ui.element("div").classes("dmr-empty-state" + (" dmr-empty-state--compact" if compact else "")) as self.root:
            self.icon = ui.icon(icon).classes("dmr-empty-state__icon")
            self.title = ui.label(title).classes("dmr-empty-state__title")
            self.description = ui.label(description or "").classes("dmr-empty-state__desc")
            self.description.set_visibility(bool(description))
        _attr(self.root, "role", "status")
        _mark(self.root, marker)
        _mark(self.title, marker, "-title")
        _mark(self.description, marker, "-desc")

    def set(self, title: str, description: str | None = None) -> None:
        self.title.set_text(title)
        self.description.set_text(description or "")
        self.description.set_visibility(bool(description))


def empty_state(title: str, *, description: str | None = None, icon: str = "inbox", marker: str | None = None,
                compact: bool = False) -> EmptyState:
    return EmptyState(title, description=description, icon=icon, marker=marker, compact=compact)


def skeleton(*, lines: int = 3, label: str | None = None, marker: str | None = None, block: bool = False) -> ui.element:
    """加载骨架：几条灰条（``block=True`` 时是一整块，给图表位用）。角色 status、aria-busy，名字是「加载中…」。
    尊重「减少动态效果」：动画由样式表在 prefers-reduced-motion 下关掉。"""
    with ui.element("div").classes("dmr-skeleton" + (" dmr-skeleton--block" if block else "")) as root:
        for index in range(1 if block else max(1, lines)):
            ui.element("div").classes("dmr-skeleton__line" + (" dmr-skeleton__line--short" if index == lines - 1 and not block else ""))
    _attr(root, "role", "status")
    _attr(root, "aria-busy", "true")
    _attr(root, "aria-label", label or tr("加载中…"))
    _mark(root, marker)
    return root


# ------------------------------------------------------------------ 定义列表

class DefinitionList:
    """键值对列表（dl / dt / dd）：``items`` 是 ``(键, 名称, 值)`` 三元组；``set_value(键, 值)`` 就地更新。"""

    def __init__(self, items: Sequence[tuple[str, str, str]] = (), *, columns: int = 2, marker: str | None = None) -> None:
        self._marker = marker
        self._values: dict[str, ui.label] = {}
        cols = max(1, min(int(columns), 4))
        with ui.element("dl").classes(f"dmr-dl dmr-dl--c{cols}") as self.root:
            pass
        _mark(self.root, marker)
        self.set_items(items)

    def set_items(self, items: Sequence[tuple[str, str, str]]) -> None:
        self.root.clear()
        self._values = {}
        with self.root:
            for key, term, value in items:
                with ui.element("div").classes("dmr-dl__item"):
                    TextElement(tag="dt", text=term).classes("dmr-dl__term")
                    label = TextElement(tag="dd", text=value).classes("dmr-dl__desc dmr-num")
                    _mark(label, self._marker, f"-{key}")
                    self._values[key] = label  # type: ignore[assignment]

    def set_value(self, key: str, value: str) -> None:
        label = self._values.get(key)
        if label is not None:
            label.set_text(value)

    def value(self, key: str) -> str | None:
        label = self._values.get(key)
        return None if label is None else label.text


def definition_list(items: Sequence[tuple[str, str, str]] = (), *, columns: int = 2, marker: str | None = None) -> DefinitionList:
    return DefinitionList(items, columns=columns, marker=marker)


# ------------------------------------------------------------------ 分段选择

def _plain_button(text: str, handler: Callable[[], Any], marker: str) -> ui.button:
    return ui.button(text, on_click=handler).mark(marker)


class Segmented:
    """分段选择（单选）：一个 role=group 的框（名字是 ``label``），里面每个选项一个按钮，当前项 ``aria-pressed=true`` 并加
    ``dmr-seg-current``。选中时先更新外观，再调 ``on_change(值)``；再点当前项不触发。"""

    def __init__(self, options: Sequence[tuple[str, str]], *, value: str | None = None, label: str,
                 on_change: Callable[[str], Any] | None = None, marker: str | None = None,
                 button_factory: ButtonFactory | None = None, icons: dict[str, str] | None = None) -> None:
        make = button_factory or _plain_button
        self._on_change = on_change
        self.value = value
        self.buttons: dict[str, ui.button] = {}
        with ui.element("div").classes("dmr-seg") as self.root:
            for key, text in options:
                button = make(text, lambda k=key: self.choose(k), f"{marker or 'seg'}-{key}")
                button.props(remove="unelevated outline").props("flat dense no-caps").classes("dmr-seg-btn")
                if icons and icons.get(key):
                    button.props(f"icon={icons[key]}")
                self.buttons[key] = button
        _attr(self.root, "role", "group")
        _attr(self.root, "aria-label", label)
        _mark(self.root, marker)
        self._show()

    def choose(self, key: str) -> Any:
        if key == self.value:
            return None
        self.set_value(key)
        if self._on_change is not None:
            return self._on_change(key)
        return None

    def set_value(self, key: str | None) -> None:
        self.value = key
        self._show()

    def _show(self) -> None:
        for key, button in self.buttons.items():
            current = key == self.value
            _attr(button, "aria-pressed", "true" if current else "false")
            if current:
                button.classes(add="dmr-seg-current")
            else:
                button.classes(remove="dmr-seg-current")


def segmented(options: Sequence[tuple[str, str]], *, value: str | None = None, label: str,
              on_change: Callable[[str], Any] | None = None, marker: str | None = None,
              button_factory: ButtonFactory | None = None, icons: dict[str, str] | None = None) -> Segmented:
    return Segmented(options, value=value, label=label, on_change=on_change, marker=marker, button_factory=button_factory,
                     icons=icons)


# ------------------------------------------------------------------ 分区标签

class SectionTabs:
    """页内分区标签（Quasar QTabs：role=tablist，方向键切换）。只管标签本身；各分区的显隐由页面在 ``on_change`` 里做。"""

    def __init__(self, tabs: Sequence[tuple[str, str]], *, value: str | None = None, label: str | None = None,
                 on_change: Callable[[str], Any] | None = None, marker: str | None = None) -> None:
        first = tabs[0][0] if tabs else None
        self._on_change = on_change
        self.tabs: dict[str, ui.tab] = {}
        with ui.tabs(value=value or first).props("dense no-caps inline-label align=left active-color=dmr-brand-text "
                                                  "indicator-color=dmr-brand").classes("dmr-tabs") as self.root:
            for key, text in tabs:
                tab = ui.tab(key, text)
                _mark(tab, marker, f"-{key}")
                self.tabs[key] = tab
        if label:
            _attr(self.root, "aria-label", label)
        _mark(self.root, marker)
        self.root.on_value_change(self._changed)

    @property
    def value(self) -> str | None:
        return self.root.value

    def set_value(self, key: str) -> None:
        self.root.set_value(key)

    def _changed(self, event: Any) -> Any:
        if self._on_change is not None:
            return self._on_change(event.value)
        return None


def section_tabs(tabs: Sequence[tuple[str, str]], *, value: str | None = None, label: str | None = None,
                 on_change: Callable[[str], Any] | None = None, marker: str | None = None) -> SectionTabs:
    return SectionTabs(tabs, value=value, label=label, on_change=on_change, marker=marker)

"""常驻状态条的界面部分（v3）：环境徽标与告警横幅、紧凑分组条带。

字段内容全部来自 ``state.build_status_bar``（纯函数、已有单元测试）；这里只负责把它原地更新到元素上：
文字、色调、详情都用 set_text / classes 就地改，不重建元素。

横幅（v2 的元素与文字原样保留，只是分两处放）：

- 环境类（替身 ``standin``、实盘 ``live``）放进 ``build_env`` 建的容器 —— 外壳把它放在顶栏里当「环境徽标」，登录页放在
  品牌栏里；没有建这个容器时与告警类放在一起。
- 告警类（失联 ``lost``）放进 ``build_banners`` 建的容器 —— 顶栏下方通栏，始终可见；横幅文字带 role=alert。

分组条带（P-16 的四组，v3 改成紧凑条带）：

- 每组一行：左侧是组标题（文字不变）+ 摘要（最差色调的图标 + 需关注项数）+ 展开按钮；右侧是本组各项，每项是「图标 +
  标签 + 值」一个紧凑块。22 项一个不少，``.mark``、文字、色调与 v2 相同。
- 默认只显示主要项（``PRIMARY_CHIPS``）与需关注项（警示、危险；有数据之后的「未知」也算），其余收起；按组展开明细。
  窄屏（< 768）收起时只留需关注项。失联且有失联前数据（``bar.stale``）时全部展开，不必点按钮。收起只靠样式，元素始终在。
- 每项可点击展开详情（QMenu 弹层：标签、值、详情），键盘可达（tabindex=0，回车或空格打开），Esc 关闭并把焦点还给该项
  （WCAG 1.4.13）。该项的可访问名称取自标签块（不设 aria-label），值块 aria-hidden、经 aria-describedby 作为说明读出。
- 外壳的席位条放进「账户与席位」组，排在本组最后一项之后；「更新于」一行在条带右上角。

图标（P-93）：每项在标签块、值块之后有一个色调图标（``theme.TONE_ICONS``），色调变了随之换名；样式把它排到最前。
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from nicegui import ui
from nicegui.elements.mixins.text_element import TextElement

from dmr_console import engineviews as EV
from dmr_console.components.theme import BANNER_ICONS, tone_class, tone_icon
from dmr_console.i18n import N_, tr, trn
from dmr_console.state import CHIP_LABELS, STATUS_BAR_FIELDS, Banner, Chip, StatusBar

# 状态条分组（P-16）：组键与组标题按显示先后；每个字段归哪一组。组内先后不在这里定，一律沿用 STATUS_BAR_FIELDS。
CHIP_GROUPS = (("run", N_("运行与模型")), ("risk", N_("风险与余量")), ("data", N_("数据与连接")), ("account", N_("账户与席位")))
CHIP_GROUP_OF = {
    "model": "run", "gate": "run", "suppressions": "run", "op_locks": "run", "env": "run", "run_mode": "run",
    "unprotected": "risk", "external": "risk", "margin_symbols": "risk", "margin_daily_loss": "risk",
    "margin_drawdown": "risk", "margin_trades": "risk", "margin_model_loss": "risk", "risk": "risk",
    "list": "data", "stream": "data", "reconcile": "data", "heartbeat": "data",
    "account": "account", "position_mode": "account", "restrictions": "account", "seat": "account",
}
SEAT_GROUP = "account"  # 外壳的席位条放进这一组，排在本组卡片之后
# 主要项：每组回答「能不能操作、有没有风险」的那一两项；收起时始终显示
PRIMARY_CHIPS = frozenset({"model", "gate", "unprotected", "risk", "stream", "heartbeat", "account", "seat"})
ENV_BANNERS = frozenset({"standin", "live"})  # 环境类横幅：放进环境徽标容器
# 引擎模式（P4，接口约定 §6.2）的环境类横幅：演练 / 真实 / 模式未知，同样放进环境徽标容器（缺省模式下不会出现这三个键）
# 登录页（§6.4 /login）：登录前只有 /health.env，知道是引擎模式、还不知道演练还是真实，徽标只写这一句（色调同「模式未知」）
ENGINE_LOGIN_BANNER = "engine_env"
ENGINE_LOGIN_TEXT = N_("引擎模式：登录后显示演练还是真实交易")
ENGINE_ENV_BANNERS = frozenset(EV.ENGINE_ENV_BANNER_KEYS) | {ENGINE_LOGIN_BANNER}
ATTENTION_TONES = frozenset({"warn", "danger"})
TONE_RANK = {"ok": 0, "info": 0, "unknown": 2, "warn": 3, "danger": 4}  # 「提示」不是问题：摘要里与「正常」同级

ButtonFactory = Callable[[str, Callable[[], object], str], object]  # 返回 ui.button（文字, 回调, 标记）


def chip_groups() -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    """(组键, 组标题源文, 本组字段)。组内按 STATUS_BAR_FIELDS 的原有先后；没登记组的字段放进最后一组，任何字段都不会因分组消失（K-40）。"""
    last = CHIP_GROUPS[-1][0]
    return tuple((key, title, tuple(f for f in STATUS_BAR_FIELDS if CHIP_GROUP_OF.get(f, last) == key))
                 for key, title in CHIP_GROUPS)


def needs_attention(chip: Chip, *, has_data: bool) -> bool:
    """需关注：警示、危险；有数据之后的「未知」也算（还没拉到任何数据时全是未知，不算）。"""
    return chip.tone in ATTENTION_TONES or (has_data and chip.tone == "unknown")


@dataclass(frozen=True)
class GroupSummary:
    tone: str  # 本组最差的色调
    attention: int  # 需关注项数
    hidden: int  # 收起时藏起来的项数（非主要、非需关注）


def engine_chip_groups() -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    """引擎模式（P4，接口约定 §6.3）的分组：组键、组标题与缺省模式相同（``CHIP_GROUPS``），字段取
    ``engineviews.ENGINE_STATUS_BAR_FIELDS``，归组取 ``ENGINE_CHIP_GROUP_OF``；没登记组的字段同样放进最后一组。"""
    last = CHIP_GROUPS[-1][0]
    return tuple((key, title, tuple(f for f in EV.ENGINE_STATUS_BAR_FIELDS if EV.ENGINE_CHIP_GROUP_OF.get(f, last) == key))
                 for key, title in CHIP_GROUPS)


def group_summary(chips: list[Chip], *, has_data: bool, primary: frozenset[str] = PRIMARY_CHIPS) -> GroupSummary:
    """一组的摘要：最差色调（危险 > 警示 > 未知 > 正常；「提示」按正常算）、需关注项数、收起时藏起来的项数。
    ``primary``：收起时始终显示的主要项（缺省模式 ``PRIMARY_CHIPS``；引擎模式 ``engineviews.ENGINE_PRIMARY_CHIPS``）。"""
    if not chips:
        return GroupSummary("unknown", 0, 0)
    worst = max(chips, key=lambda c: TONE_RANK.get(c.tone, TONE_RANK["unknown"])).tone
    worst = "ok" if worst == "info" else worst  # 只有提示与正常时，摘要显示「正常」
    attention = sum(1 for c in chips if needs_attention(c, has_data=has_data))
    hidden = sum(1 for c in chips if c.key not in primary and not needs_attention(c, has_data=has_data))
    return GroupSummary(worst if worst in TONE_RANK else "unknown", attention, hidden)


def summary_text(summary: GroupSummary, *, has_data: bool) -> str:
    """摘要的完整说法（读屏与悬停提示用）。"""
    if not has_data:
        return tr("等待数据")
    if summary.attention:
        return trn("{n} 项需关注", summary.attention).format(n=summary.attention)
    return tr("全部正常")


@dataclass
class _ChipView:
    box: ui.element
    value: ui.label
    icon: ui.icon
    pop_value: ui.label
    pop_detail: ui.label
    tone: str = "unknown"
    attention: bool = False


@dataclass
class _GroupView:
    box: ui.element
    summary: ui.element
    summary_icon: ui.icon
    summary_count: ui.label
    toggle: ui.button | None
    title: str
    keys: tuple[str, ...]
    open: bool = False
    tone: str = "unknown"
    hidden: int = field(default=-1)


class StatusBarView:
    def __init__(self, *, engine: bool = False) -> None:
        """``engine``：构建时按引擎模式的字段表（P4，接口约定 §6.3；外壳按 ``engineviews.is_engine`` 决定）。缺省是原来的 22 项。"""
        if engine:
            self._labels: dict[str, str] = dict(EV.ENGINE_CHIP_LABELS)
            self._group_of: dict[str, str] = dict(EV.ENGINE_CHIP_GROUP_OF)
            self._primary: frozenset[str] = EV.ENGINE_PRIMARY_CHIPS
            self._layout = engine_chip_groups()
        else:
            self._labels = CHIP_LABELS
            self._group_of = CHIP_GROUP_OF
            self._primary = PRIMARY_CHIPS
            self._layout = chip_groups()
        self.root: ui.element | None = None  # 状态条的根元素（dmr-statusbar）；引擎链路不正常时外壳给它加类
        self._banner_box: ui.element | None = None
        self._env_box: ui.element | None = None
        self._signatures: dict[str, tuple] = {}
        self._banner_details: dict[str, ui.label] = {}
        self._chips: dict[str, _ChipView] = {}
        self._groups: dict[str, _GroupView] = {}
        self._chips_box: ui.element | None = None
        self._updated: ui.label | None = None
        self._stale = False
        self._has_data: bool | None = None

    # ------------------------------------------------------------ 构建

    def build_env(self) -> None:
        """环境徽标的容器（替身、实盘）。外壳放在顶栏，登录页放在品牌栏。"""
        self._env_box = ui.element("div").classes("dmr-env").mark("env-badge")

    def build_banners(self) -> None:
        """告警横幅的容器（失联；没建环境容器时环境类也在这里）。通栏，始终可见。"""
        self._banner_box = ui.column().classes("dmr-banners gap-0").mark("banners")

    def build_chips(self, seat_bar: Callable[[], None] | None = None, *, make_button: ButtonFactory | None = None) -> None:
        """``seat_bar``：外壳的席位条构建函数，在「账户与席位」组里、本组各项之后调用（P-16 合并呈现）。
        ``make_button``：建「展开明细」按钮用的工厂（外壳传 ``utility_button``，失联时与全部按钮一起禁用）；不给就不建按钮。"""
        with ui.column().classes("w-full gap-1 dmr-statusbar").mark("statusbar") as self.root:
            with ui.element("div").classes("dmr-chips") as self._chips_box:
                for group, title, keys in self._layout:
                    self._groups[group] = self._build_group(group, tr(title), keys, seat_bar if group == SEAT_GROUP else None,
                                                            make_button)
            self._updated = ui.label("").classes("dmr-updated").mark("status-updated")
        self._chips_box.props["role"] = "region"
        self._chips_box.props["aria-label"] = tr("系统状态")

    def _build_group(self, group: str, title: str, keys: tuple[str, ...], seat_bar: Callable[[], None] | None,
                     make_button: ButtonFactory | None) -> _GroupView:
        with ui.element("div").classes(f"dmr-chip-group dmr-chip-group-{group}").mark(f"chip-group-{group}") as box:
            # 组标题：文字就是组名（K-40 不变）；摘要与展开按钮是它的子元素，排在文字之后
            with ui.label(title).classes("dmr-chip-group-title"):
                with ui.element("span").classes("dmr-chip-sum dmr-chip-sum--unknown").mark(f"chip-sum-{group}") as summary:
                    summary_icon = ui.icon(tone_icon("unknown")).classes("dmr-chip-sum__icon")
                    summary_count = TextElement(tag="span", text="").classes("dmr-chip-sum__count")
                toggle = None
                if make_button is not None:
                    toggle = make_button("", lambda g=group: self.toggle_group(g), f"chip-toggle-{group}")
                    toggle.props("flat dense round icon=expand_more aria-expanded=false").classes("dmr-chip-toggle")
            with ui.element("div").classes("dmr-chip-group-cards"):
                for key in keys:
                    self._chips[key] = self._build_chip(key)
                if seat_bar is not None:
                    seat_bar()
        summary.props["role"] = "img"
        view = _GroupView(box=box, summary=summary, summary_icon=summary_icon, summary_count=summary_count, toggle=toggle,
                          title=title, keys=keys)
        self._label_toggle(view)
        return view

    def _build_chip(self, key: str) -> _ChipView:
        rank = " dmr-chip-primary" if key in self._primary else ""
        label_text = tr(self._labels[key])
        with ui.element("div").classes(f"dmr-chip{rank} {tone_class('unknown')}").mark(f"chip-box-{key}") as box:
            ui.label(label_text).classes("dmr-chip-label")
            value = ui.label(tr("未知")).classes("dmr-chip-value").mark(f"chip-{key}")
            # 详情弹层（取代 v2 的悬停提示，1.4.13）：点击或回车打开，Esc 关闭，焦点回到这一项
            with ui.menu().props('anchor="bottom left" self="top left" role=dialog').classes("dmr-chip-pop") as menu:
                ui.label(label_text).classes("dmr-chip-pop__title")
                pop_value = ui.label("").classes("dmr-chip-pop__value")
                pop_detail = ui.label("").classes("dmr-chip-pop__detail")
            icon = ui.icon(tone_icon("unknown")).classes("dmr-chip-icon")  # 排在标签、值之后（K-61）；样式把它放到最前
        # 可访问名称取自可见的标签块（不用 aria-label：页面级 get_by_label 按子串匹配，「合约数余量」会撞上 K 线页的「合约」输入框）；
        # 值块不进名字（否则名字含「模型 1 · …」会与切换弹窗的同名选项按钮混淆），经 aria-describedby 作为说明读出
        for name, attr in (("tabindex", "0"), ("role", "button"), ("aria-haspopup", "dialog"), ("aria-expanded", "false"),
                           ("aria-describedby", value.html_id)):
            box.props[name] = attr
        value.props["aria-hidden"] = "true"
        menu.props["aria-label"] = label_text

        def expanded(event) -> None:  # 弹层开合时同步 aria-expanded
            box.props["aria-expanded"] = "true" if event.value else "false"

        menu.on_value_change(expanded)
        # role=button 的约定：空格与回车都能打开（QMenu 自己只认回车；空格另接，并阻止页面随空格滚动，G5 N11）
        box.on("keydown.space.prevent", menu.open)
        return _ChipView(box=box, value=value, icon=icon, pop_value=pop_value, pop_detail=pop_detail)

    # ------------------------------------------------------------ 展开与收起

    def toggle_group(self, group: str) -> None:
        view = self._groups.get(group)
        if view is not None:
            self.set_group_open(group, not view.open)

    def set_group_open(self, group: str, open_: bool) -> None:
        view = self._groups.get(group)
        if view is None:
            return
        view.open = open_
        if open_:
            view.box.classes(add="dmr-chip-group-open")
        else:
            view.box.classes(remove="dmr-chip-group-open")
        self._label_toggle(view)

    def group_open(self, group: str) -> bool:
        view = self._groups.get(group)
        return bool(view and view.open)

    @staticmethod
    def _label_toggle(view: _GroupView) -> None:
        if view.toggle is None:
            return
        view.toggle.props["icon"] = "expand_less" if view.open else "expand_more"
        view.toggle.props["aria-expanded"] = "true" if view.open else "false"
        name = (tr("收起「{group}」明细") if view.open else tr("展开「{group}」全部明细")).format(group=view.title)
        view.toggle.props["aria-label"] = name
        view.toggle.props["title"] = name

    # ------------------------------------------------------------ 更新

    def update(self, bar: StatusBar) -> None:
        self.update_banners(bar.banners)
        has_data_changed = bar.has_data != self._has_data
        self._has_data = bar.has_data
        by_group: dict[str, list[Chip]] = {}
        for chip in bar.chips:
            view = self._chips.get(chip.key)
            if view is None:
                continue
            by_group.setdefault(self._group_of.get(chip.key, CHIP_GROUPS[-1][0]), []).append(chip)
            view.value.set_text(chip.text)
            view.pop_value.set_text(chip.text)
            view.pop_detail.set_text(chip.detail)
            view.pop_detail.set_visibility(bool(chip.detail))
            if chip.tone != view.tone:
                view.box.classes(remove=tone_class(view.tone), add=tone_class(chip.tone))
                view.icon.set_name(tone_icon(chip.tone))
                view.tone = chip.tone
            attention = needs_attention(chip, has_data=bar.has_data)
            if attention != view.attention or has_data_changed:
                view.attention = attention
                if attention:
                    view.box.classes(add="dmr-chip-attn")
                else:
                    view.box.classes(remove="dmr-chip-attn")
        for group, view in self._groups.items():
            self._update_summary(view, by_group.get(group, []), has_data=bar.has_data)
        if self._updated is not None:
            self._updated.set_text(bar.updated_text)
        if bar.stale != self._stale:  # 按已有的 bar.stale（失联且有失联前的数据）切过期样式；色调保持失联前的值
            self._stale = bar.stale
            for element, name in ((self._chips_box, "dmr-stale"), (self._updated, "dmr-updated-stale")):
                if element is None:
                    continue
                if bar.stale:
                    element.classes(add=name)
                else:
                    element.classes(remove=name)

    def _update_summary(self, view: _GroupView, chips: list[Chip], *, has_data: bool) -> None:
        summary = group_summary(chips, has_data=has_data, primary=self._primary)
        tone = summary.tone if has_data else "unknown"
        if tone != view.tone:
            view.summary.classes(remove=f"dmr-chip-sum--{view.tone}", add=f"dmr-chip-sum--{tone}")
            view.summary_icon.set_name(tone_icon(tone))
            view.tone = tone
        view.summary_count.set_text(str(summary.attention) if summary.attention else "")
        text = tr("{group}：{summary}").format(group=view.title, summary=summary_text(summary, has_data=has_data))
        view.summary.props["aria-label"] = text
        view.summary.props["title"] = text
        if summary.hidden != view.hidden:
            view.hidden = summary.hidden
            if summary.hidden:
                view.box.classes(remove="dmr-chip-group-full")
            else:
                view.box.classes(add="dmr-chip-group-full")

    def update_banners(self, banners: tuple[Banner, ...]) -> None:
        """横幅集合（哪几条、什么文字）变了才重建；详情文字（如「已失联 20 秒」）每次就地更新。"""
        groups: dict[str, list[Banner]] = {"env": [], "alert": []}
        for banner in banners:
            env = (banner.key in ENV_BANNERS or banner.key in ENGINE_ENV_BANNERS) and self._env_box is not None
            groups["env" if env else "alert"].append(banner)
        for name, box in (("env", self._env_box), ("alert", self._banner_box)):
            if box is None:
                continue
            subset = groups[name]
            signature = tuple((b.key, b.text, b.tone) for b in subset)
            if signature == self._signatures.get(name):
                continue
            box.clear()
            for banner in subset:
                self._banner_details.pop(banner.key, None)
            with box:
                for banner in subset:
                    self._build_banner(banner, alert=name == "alert")
            self._signatures[name] = signature
        for banner in banners:
            label = self._banner_details.get(banner.key)
            if label is not None:
                label.set_text(banner.detail)
                label.set_visibility(bool(banner.detail))

    def _build_banner(self, banner: Banner, *, alert: bool) -> None:
        # 按已有的 banner.key 追加 dmr-banner-lost / -standin / -live：失联条与实盘条同为红底，靠斜纹与底边粗细区分
        with ui.column().classes(f"dmr-banner dmr-banner-{banner.tone} dmr-banner-{banner.key} gap-0").mark(f"banner-{banner.key}"):
            text = ui.label(banner.text).classes("dmr-banner-text").mark(f"banner-text-{banner.key}")
            if alert and banner.tone == "danger":
                text.props["role"] = "alert"
            self._banner_details[banner.key] = ui.label(banner.detail).classes("dmr-banner-detail").mark(f"banner-detail-{banner.key}")
            self._banner_details[banner.key].set_visibility(bool(banner.detail))
            ui.icon(BANNER_ICONS.get(banner.key, "warning")).classes("dmr-banner-icon")  # 样式放到文字前面

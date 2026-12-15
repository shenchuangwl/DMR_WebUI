"""已登录页面共用的外壳（v3）：顶栏、左侧分组导航、常驻状态条、定时拉取与界面刷新、失联时按钮禁用。

版面（样式全在 ``theme.STYLE_TAG``，断点 1024 / 1280 / 1440）：

- 顶栏（页眉，固定，56px）：导航菜单按钮（< 1024）、品牌、环境徽标（替身 / 实盘横幅）、链路状态点、权益与可用保证金、
  席位状态、告警铃、本机时区、语言切换、涨跌色切换、明暗主题、操作员与退出登录。宽度 < 1024 时右侧这组设置收进导航菜单。
- 失联横幅在顶栏下方通栏，始终可见。
- 左侧分组导航（``<nav>``，五组）：宽 ≥ 1280 展开 232px；1024–1279 收成 64px 图标栏（名字仍是可访问名称，悬停看原生 title）；
  < 1024 收进抽屉，由「导航菜单」按钮打开（同一组链接，只切样式，``.mark`` 各一份）。当前页 ``aria-current=page``。
- 正文容器 ``.dmr-main``（普通 div；页面唯一的 main 地标是 NiceGUI 的 q-page）：紧凑状态条、分区错误行（role=status）、
  重连提示（role=alert）、各页正文（``body``）。「跳到正文」直达各页正文（页头在最前），跳过 22 个状态卡。

两个定时器，各干各的：

- 拉取（``poll_interval_s``）：``controller.refresh_if_due`` 向内核要数据；失联、超时都在控制器里判定，这里不处理异常。
  每页都额外拉 ``alerts``（告警铃要用）。
- 刷新（``tick_s``）：只读控制器里的缓存，把状态条、顶栏、按钮、页头新鲜度原地更新；不请求内核，所以内核卡住时
  「已失联 N 秒」照样走。

表格只在对应数据的版本号变了才重画；按钮的启用状态每个刷新周期都按最新的链路状态重算。

浏览器与控制台断线重连（P-91）：重连后 ``RECONNECT_WINDOW_S`` 秒内到达的界面事件一律作废（断线期间点的按钮会在重连时
被 Socket.IO 补发），并在分区错误行下面提示一段时间；判定在 ``dmr_console.reconnect``。

界面语言（v3）：建页时按本浏览器会话的偏好（``prefs.locale_for``）设当前语言；两个定时器与界面事件入口（P-91 的包装里，
投递事件之前）也设成同一语言，所以定时刷新与按钮回调里的文字都是当前语言。切换语言写 ``prefs.set_locale`` 后整页重载。
``<html lang>`` 用 ``ui.query('html')`` 设；浏览器标签页标题按语言设（中文下与 v2 相同）。

涨跌色习惯（v3）：``prefs.set_updown`` 后给 ``body`` 加或去掉 ``dmr-updown-cn``（``--dmr-up / --dmr-down`` 互换），当前页立即生效；
需要随之重画的部分（K 线等画布）用 ``on_updown_change`` 登记。

明暗主题（P-10）：顶栏「浅色 / 深色 / 跟随系统」三选一。偏好只记在本进程内存里（按浏览器会话编号，P-92 选 A），
没有记录就是跟随系统（与 ``run_kwargs`` 的 ``dark=None`` 相同）；控制台重启后全部回到跟随系统。每页用 ``ui.dark_mode``
按偏好设明暗，切换后当前页立即生效，换页与同一浏览器的其他标签页（下一个刷新周期）保持一致。

告警铃：显示自本会话上次查看告警以来的新告警数（``prefs.alerts_seen``），点进 ``/oplog?section=alerts``。在该地址下
数据到齐后外壳自动记为已读（``mark_alerts_seen``）；页面也可以在显示告警分区时自己调用。

页头与新鲜度：页面调 ``shell.page_header(...)``（``kit.page_header``），外壳每个刷新周期写「更新于 N 秒前」；
超过 3 个拉取周期（或失联）转琥珀色。
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timezone, tzinfo
from typing import Any, Union

from fastapi.responses import RedirectResponse
from nicegui import Client, ui
from nicegui.elements.mixins.text_element import TextElement

from dmr_console import engineviews as EV
from dmr_console import operations as O
from dmr_console import prefs
from dmr_console.app import LOGIN_PATH, TITLE, ConsoleUi
from dmr_console.components import kit
from dmr_console.components.statusbar import StatusBarView
from dmr_console.components.theme import DANGER_ICON, STYLE_TAG, UPDOWN_CLASS, with_icon
from dmr_console.fmt import DASH, fmt_age, fmt_money
from dmr_console.i18n import HTML_LANG, LOCALE_NAMES, LOCALES, N_, reset_locale, tr, trn, use_locale
from dmr_console.live import LiveController
from dmr_console.reconnect import RECONNECT_WINDOW_S, ReconnectGuard
from dmr_console.session import ConsoleSession
from dmr_console.state import StatusBar, utility_enabled

log = logging.getLogger(__name__)

# 导航（v3 信息架构，方案 §2）：(键, 链接文字源文, 路由)。分组见 NAV_GROUPS；「替身开发」不在这里，只在替身环境显示。
NAV = (("overview", N_("总览"), "/"), ("positions", N_("持仓"), "/positions"), ("risk", N_("风险中心"), "/risk"),
       ("strategy", N_("策略"), "/strategy"), ("kline", N_("K 线"), "/kline"), ("watchlist", N_("选币名单"), "/watchlist"),
       ("trades", N_("逐笔交易"), "/trades"), ("stats", N_("统计"), "/stats"), ("oplog", N_("操作日志"), "/oplog"),
       ("settings", N_("设置"), "/settings"))
NAV_GROUPS = (("workspace", N_("工作台"), ("overview",)), ("trading", N_("交易"), ("positions", "risk")),
              ("strategy", N_("策略与行情"), ("strategy", "kline", "watchlist")),
              ("analytics", N_("复盘分析"), ("trades", "stats")), ("system", N_("审计与系统"), ("oplog", "settings")))
DEV_NAV = ("dev", N_("替身开发"), "/dev")
DEV_GROUP = "system"  # 「替身开发」排在这一组的最后
# 导航图标：Material Icons Outlined 连字名（o_ 前缀，随 NiceGUI 本地字体）；Quasar 标为 aria-hidden，名字仍是链接文字
NAV_ICONS = {"overview": "o_space_dashboard", "positions": "o_account_balance_wallet", "risk": "o_shield",
             "strategy": "o_insights", "kline": "o_candlestick_chart", "watchlist": "o_checklist", "trades": "o_receipt_long",
             "stats": "o_bar_chart", "oplog": "o_history", "settings": "o_settings", "dev": "o_construction"}
# 引擎模式（P4，接口约定 §6.4）另有两个链接：(键, 链接文字源文, 路由, 所在的组)，各排在所在组的最后，只在引擎模式建出来。
# 图标另放 ENGINE_NAV_ICONS：NAV_ICONS 的键被现有测试按「NAV + 替身开发」钉住（见报告 C2.md）
ENGINE_NAV = (("orders", N_("订单成交"), "/orders", "trading"), ("tasks", N_("多币种任务"), "/tasks", "strategy"))
ENGINE_NAV_ICONS = {"orders": "o_receipt", "tasks": "o_view_list"}
NAV_MENU_TEXT = N_("导航菜单")  # 宽度 < 1024 时打开导航抽屉的按钮；展开的是同一组链接（不复制，.mark 仍各一份）
NAV_LABEL = N_("主导航")
PAGE_TITLES = {key: text for key, text, _ in NAV} | {DEV_NAV[0]: DEV_NAV[1]} | {key: text for key, text, _, _ in ENGINE_NAV}
BRAND = N_("DMR 控制台")  # 与 labels.TITLE 相同的产品名（这里只做翻译标记）
PART_NAMES = {"state": N_("总状态"), "positions": N_("登记持仓"), "external": N_("待确认与外部持仓"), "oplog": N_("操作日志"),
              "alerts": N_("告警")}
PART_ERROR = N_("{part}：{error}")
PART_SEPARATOR = N_("；")
RECONNECT_NOTICE = N_("连接刚恢复：断线期间的操作未执行，请确认当前状态后重新操作")
ALERTS_PATH = "/oplog?section=alerts"  # 告警铃指向操作日志页的告警分区（与总览「查看全部」同一地址，P-93）
# 主题三选一（P-10）：(键, 按钮文字, ui.dark_mode 的取值, 图标)。图标是 Material Icons 连字名（Quasar 渲染为 aria-hidden），
# 按钮的可访问名称就是文字；三个按钮外面一个 role=group 的框，名字是 THEME_GROUP_NAME。
THEME_CHOICES = (("light", N_("浅色"), False, "light_mode"), ("dark", N_("深色"), True, "dark_mode"),
                 ("auto", N_("跟随系统"), None, "brightness_auto"))
THEME_GROUP_NAME = N_("界面主题")
LOCALE_GROUP_NAME = N_("界面语言")
# 涨跌色习惯（v3）：(键, 按钮文字)。按钮里两个小三角分别画成该习惯的涨色、跌色（固定色，不随习惯互换）。
UPDOWN_CHOICES = ((prefs.UPDOWN_GLOBAL, N_("绿涨红跌")), (prefs.UPDOWN_CN, N_("红涨绿跌")))
UPDOWN_ARROWS = {prefs.UPDOWN_GLOBAL: ("dmr-ud--green", "dmr-ud--red"), prefs.UPDOWN_CN: ("dmr-ud--red", "dmr-ud--green")}
UPDOWN_GROUP_NAME = N_("涨跌颜色")
FRESH_STALE_POLLS = 3  # 页头「更新于」超过几个拉取周期转琥珀色
# 浏览器会话编号 → True（深色）/ False（浅色）；没有这一项 = 跟随系统。只在内存里，不进 app.storage（结构规则 4）。
_THEME_PREFS: dict[str, bool] = {}
LOGIN_MESSAGES = {
    "expired": N_("会话已过期或已失效，请重新登录"),
    "bye": N_("已退出登录"),
    "bye_unconfirmed": N_("已退出；内核暂时没有确认，该会话会在闲置后自动过期"),
}


def theme_preference(browser_id: str | None) -> bool | None:
    """这个浏览器会话选的主题：True 深色、False 浅色、None 跟随系统（没选过，或者选回了跟随系统）。"""
    return _THEME_PREFS.get(browser_id) if browser_id else None


def set_theme_preference(browser_id: str | None, dark: bool | None) -> None:
    """记下这个浏览器会话的主题。选回「跟随系统」就删掉这一项（内存里只留显式的浅色或深色）。"""
    if not browser_id:
        return
    if dark is None:
        _THEME_PREFS.pop(browser_id, None)
    else:
        _THEME_PREFS[browser_id] = bool(dark)


def nav_groups() -> list[tuple[str, str, list[tuple[str, str, str]]]]:
    """把 NAV 按 ``NAV_GROUPS`` 分组：[(组键, 分组文字源文, [(键, 链接文字源文, 路由), ...]), ...]。

    没登记组的导航项落进最后一组，不会从导航上消失；组内按 NAV 的先后排列。"""
    order = [item[0] for item in NAV]
    grouped = {key for _, _, keys in NAV_GROUPS for key in keys}
    groups = [(gkey, title, [item for item in NAV if item[0] in keys]) for gkey, title, keys in NAV_GROUPS]
    groups[-1][2].extend(item for item in NAV if item[0] not in grouped)
    for _, _, items in groups:
        items.sort(key=lambda item: order.index(item[0]))
    return groups


def page_title(page: str) -> str:
    """浏览器标签页标题：「页面 · 产品名」，按当前语言（中文下与 v2 的 ``title=`` 相同）。"""
    name = PAGE_TITLES.get(page)
    return tr("{page} · {title}").format(page=tr(name), title=tr(TITLE)) if name else tr(TITLE)


def apply_document(locale: str, updown: str | None = None) -> ui.query:
    """``<html lang>`` 跟随语言（WCAG 3.1.1）；涨跌色为「红涨绿跌」时给 body 加 ``dmr-updown-cn``。返回 body 的查询对象。"""
    ui.query("html").props(f"lang={HTML_LANG.get(locale, HTML_LANG[LOCALES[0]])}")
    body = ui.query("body")
    if updown == prefs.UPDOWN_CN:
        body.classes(add=UPDOWN_CLASS)
    return body


def utc_offset_label(tz: tzinfo | None, now_ms: int) -> str:
    """本机时区的偏移标注，例如 ``UTC+07:00``（不随语言变）。"""
    moment = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).astimezone(tz)
    offset = moment.utcoffset()
    if offset is None:
        return "UTC"
    minutes = int(offset.total_seconds() // 60)
    sign = "+" if minutes >= 0 else "-"
    hours, rest = divmod(abs(minutes), 60)
    return f"UTC{sign}{hours:02d}:{rest:02d}"


def alert_id(item: Any) -> int | None:
    value = item.get("id") if isinstance(item, Mapping) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def newest_alert_id(alerts: Any) -> int | None:
    ids = [i for i in map(alert_id, alerts if isinstance(alerts, list) else []) if i is not None]
    return max(ids) if ids else None


def new_alerts(alerts: Any, seen: str | None) -> list[Mapping]:
    """自上次查看以来的新告警：编号大于已读位置的条目；从没看过（或位置无法解析）时全部算新。"""
    items = [a for a in (alerts if isinstance(alerts, list) else []) if isinstance(a, Mapping)]
    try:
        mark = int(seen) if seen is not None else None
    except ValueError:
        mark = None
    if mark is None:
        return items
    return [a for a in items if (alert_id(a) or 0) > mark]


def bell_tone(items: Sequence[Mapping]) -> str:
    """告警铃角标的语气：有严重 → 危险；有警告 → 警示；其余 → 提示。级别不是字符串的条目（坏数据）不参与，不抛异常。"""
    levels = {level for a in items if isinstance(a, Mapping) and isinstance(level := a.get("level"), str)}
    if "critical" in levels:
        return "danger"
    if "warning" in levels:
        return "warn"
    return "info"


def freshness(fetched_ms: Mapping[str, int], parts: Sequence[str], *, now_ms: int, poll_s: float) -> tuple[int | None, bool]:
    """页面数据的新鲜度：(距最旧一部分最近一次成功拉取的毫秒数, 是否过期)。有部分还没拉到时返回 (None, False)。
    过期 = 超过 ``FRESH_STALE_POLLS`` 个拉取周期。"""
    times = [fetched_ms.get(p) for p in parts]
    if not times or any(t is None for t in times):
        return None, False
    age = max(0, now_ms - min(t for t in times if t is not None))
    return age, age > FRESH_STALE_POLLS * poll_s * 1000


def freshness_text(age_ms: int | None) -> str:
    if age_ms is None:
        return tr("尚未取得数据")
    if age_ms < 1000:
        return tr("刚刚更新")
    return tr("更新于 {age}").format(age=fmt_age(age_ms))


def _request_query() -> dict[str, str]:
    """本页地址里的查询参数（例如 ``section=alerts``）；取不到就是空。"""
    try:
        request = ui.context.client.request
    except Exception:  # noqa: BLE001 - 不在页面请求里
        return {}
    return {str(k): str(v) for k, v in request.query_params.items()} if request is not None else {}


class Shell:
    def __init__(self, console: ConsoleUi, browser_id: str, session: ConsoleSession, controller: LiveController, *, page: str,
                 parts: tuple[str, ...], locale: str | None = None, query: Mapping[str, str] | None = None) -> None:
        self.console = console
        self.browser_id = browser_id
        self.session = session
        self.controller = controller
        self.page = page
        self.parts = parts
        self.poll_parts = tuple(dict.fromkeys((*parts, "alerts")))  # 每页都拉告警：告警铃要用
        self.locale = locale or prefs.locale_for(browser_id)
        self.updown = prefs.updown_for(browser_id)
        self.query = dict(query or {})
        self.engine = EV.is_engine(controller.state, controller.env_hint)  # P4：构建时按哪种模式搭（状态条字段表、导航）
        self.statusbar = StatusBarView(engine=self.engine)
        self.body: ui.element
        self.main: ui.element
        self._utility: list[tuple[ui.button, Callable[[], bool]]] = []
        self._updaters: list[Callable[[], None]] = []
        self._pollers: list[Callable[[], Awaitable[object]]] = []
        self._errors: ui.label | None = None
        self._leaving = False
        self.actions = controller.actions
        self._seat_buttons: dict[str, ui.button] = {}
        self._seat_message: ui.label | None = None
        self._dev_link: ui.link | None = None
        self._lost_marked = False
        self._reconnect = ReconnectGuard(RECONNECT_WINDOW_S, clock=lambda: console.clock.now_ms() / 1000)
        self._reconnect_notice: ui.label | None = None
        self._nav_menu: ui.element | None = None
        self._nav_toggle: ui.button | None = None
        self._nav_open = False
        self.theme: bool | None = theme_preference(browser_id)  # 本页当前的明暗（P-10）：None = 跟随系统
        self._dark: ui.dark_mode | None = None
        self._theme_buttons: dict[str, ui.button] = {}
        self._theme_listeners: list[Callable[[], None]] = []
        self._updown_listeners: list[Callable[[], None]] = []
        self._updown_switch: kit.Segmented | None = None
        self._body_query: Any = None
        self._link_dot: kit.StatusDot | None = None
        self._account: dict[str, TextElement] = {}
        self._account_box: ui.element | None = None
        self._seat_pill: kit.Badge | None = None
        self._bell: ui.link | None = None
        self._bell_count: TextElement | None = None
        self._bell_tone = "info"
        self._page_header: kit.PageHeader | None = None
        self._fresh_parts: tuple[str, ...] = parts
        self._client: Client | None = None
        # 引擎模式（P4）：正文最上面那一行、链路标红的状态；运行中模式变了就整页重载（_follow_mode）
        self._engine_notice: ui.label | None = None
        self._engine_bad = False
        self._mode_reload = False

    # ------------------------------------------------------------ 构建

    def build(self) -> None:
        ui.add_head_html(STYLE_TAG)
        self._body_query = apply_document(self.locale, self.updown)
        ui.page_title(page_title(self.page))
        self._dark = ui.dark_mode(self.theme)  # P-10：按本浏览器会话的偏好设明暗；None 即跟随系统（现状）
        with ui.header(elevated=False).classes("dmr-header"):
            with ui.element("div").classes("dmr-topbar"):
                self._build_nav_toggle()
                self._build_brand()
                self.statusbar.build_env()  # 环境徽标：替身 / 实盘横幅（元素与文字同 v2）
                self._build_link()
                self._build_account()
                self._build_seat_status()
                ui.element("div").classes("dmr-topbar-spacer")
                self._build_bell()
                with ui.element("div").classes("dmr-topbar-tools").mark("topbar-tools") as tools:
                    self._build_tz()
                    self._build_locale_switch()
                    self._build_updown_switch()
                    self._build_theme_switch()
                    ui.label(tr("操作员：{name}").format(name=self.session.operator)).classes("dmr-operator").mark("operator-name")
                    logout = self.utility_button(tr("退出登录"), self._logout, "btn-logout").props(
                        "icon=o_logout color=dmr-header-text-2").classes("dmr-logout")
                    logout.props["title"] = tr("退出登录")  # 1024–1279 只显示图标时的悬停提示
                tools.on("keydown.esc", self._close_nav_by_key)  # < 1024 时这组设置收进抽屉：在这里按 Esc 也收起抽屉
            self.statusbar.build_banners()  # 失联横幅：顶栏下方通栏
            self._build_nav()
            scrim = ui.element("div").classes("dmr-nav-scrim")
            scrim.props["aria-hidden"] = "true"
            scrim.on("click", lambda: self._set_nav_open(False))
        # 正文容器是普通 div：Quasar 的 q-page 本身渲染成 <main>，再套一层会出现两个 main 地标（G5 N7，WCAG 1.3.1）
        with ui.element("div").classes("dmr-main") as self.main:
            self.statusbar.build_chips(seat_bar=self._build_seat, make_button=self.utility_button)  # 席位条在「账户与席位」组（P-16）
            self._errors = kit.kernel_text(ui.label("").classes("dmr-part-errors dmr-kernel-text").mark("part-errors"))
            self._errors.props["role"] = "status"
            self._reconnect_notice = ui.label("").classes("dmr-reconnect-notice").mark("reconnect-notice")
            self._reconnect_notice.props["role"] = "alert"
            self.body = ui.column().classes("w-full gap-3 dmr-body")
            if EV.is_engine(self.controller.state, self.controller.env_hint):
                with self.body:  # 引擎失联、读不到账本时正文最上面那一行（§6.2 第 2 条）；链路正常时隐藏
                    self._engine_notice = ui.label("").classes("dmr-eng-notice").mark("engine-notice")
                self._engine_notice.props["role"] = "status"
                self._engine_notice.set_visibility(False)
        # 「跳到正文」的目标是各页正文（页头在最前），跳过状态条：跳过后下一个 Tab 落在正文里的第一个控件（G5 N6）
        ui.skip_link(tr("跳到正文"), target=self.body).classes("dmr-skip-link")

    def _build_nav_toggle(self) -> None:
        """「导航菜单」按钮（< 1024 才显示）：按「不改变内核状态的按钮」处理，失联时与全部按钮一起禁用（既有规则）。"""
        self._nav_toggle = self.utility_button(tr(NAV_MENU_TEXT), self._toggle_nav, "nav-toggle")
        self._nav_toggle.props("icon=menu color=dmr-header-text-2 aria-expanded=false").classes("dmr-nav-toggle")
        self._nav_toggle.on("keydown.esc", self._close_nav_by_key)

    def _build_brand(self) -> None:
        with ui.element("div").classes("dmr-brand"):
            with ui.element("span").classes("dmr-brand-mark") as mark:
                ui.icon("o_candlestick_chart").classes("dmr-brand-mark__icon")
            mark.props["aria-hidden"] = "true"
            ui.label(tr(TITLE)).classes("dmr-title")

    def _build_link(self) -> None:
        self._link_dot = kit.status_dot("unknown", label=tr("正在连接内核"), marker="link-status")
        self._link_dot.root.classes("dmr-link")

    def _build_account(self) -> None:
        with ui.element("div").classes("dmr-acct").mark("topbar-account") as self._account_box:
            for key, label in (("equity", N_("权益")), ("available", N_("可用保证金"))):
                with ui.element("div").classes("dmr-acct__item"):
                    ui.label(tr(label)).classes("dmr-acct__label")
                    with ui.element("div").classes("dmr-acct__value dmr-num"):
                        self._account[key] = TextElement(tag="span", text=DASH).mark(f"topbar-{key}")
                        TextElement(tag="span", text="USDT").classes("dmr-acct__unit")

    def _build_seat_status(self) -> None:
        self._seat_pill = kit.pill(DASH, tone="unknown", icon="o_event_seat", marker="topbar-seat")
        self._seat_pill.root.classes("dmr-seat-pill")

    def _build_bell(self) -> None:
        with ui.link("", ALERTS_PATH).classes("dmr-bell").mark("alerts-bell") as self._bell:
            ui.icon("o_notifications").classes("dmr-bell__icon")
            self._bell_count = TextElement(tag="span", text="").classes("dmr-bell__count dmr-bell__count--info").mark(
                "alerts-bell-count")
            self._bell_count.props["aria-hidden"] = "true"
            self._bell_count.set_visibility(False)
        self._label_bell(0)

    def _build_tz(self) -> None:
        text = utc_offset_label(self.console.tz, self.console.clock.now_ms())
        with ui.element("div").classes("dmr-tz").mark("topbar-tz") as box:
            ui.icon("o_schedule").classes("dmr-tz__icon")
            ui.label(text).classes("dmr-tz__text dmr-num")
        box.props["title"] = tr("本机时区：{tz}").format(tz=text)

    def _build_locale_switch(self) -> None:
        """语言切换（中文 / English）：按钮文字各用本语言书写，任何界面语言下都不翻译。"""
        switch = kit.segmented([(code, LOCALE_NAMES[code]) for code in LOCALES], value=self.locale, label=tr(LOCALE_GROUP_NAME),
                               on_change=self.choose_locale, marker="locale", button_factory=self.utility_button)
        switch.root.classes("dmr-locale-switch")
        for code, button in switch.buttons.items():
            button.props["lang"] = HTML_LANG[code]
            button.props("color=dmr-header-text-2")

    def _build_updown_switch(self) -> None:
        switch = kit.segmented([(key, tr(text)) for key, text in UPDOWN_CHOICES], value=self.updown,
                               label=tr(UPDOWN_GROUP_NAME), on_change=self.choose_updown, marker="updown",
                               button_factory=self.utility_button)
        switch.root.classes("dmr-updown-switch")
        for key, button in switch.buttons.items():
            button.props("color=dmr-header-text-2")
            button.props["title"] = tr(dict(UPDOWN_CHOICES)[key])
            up, down = UPDOWN_ARROWS[key]
            with button:
                ui.icon("arrow_drop_up").classes(f"dmr-ud {up}")
                ui.icon("arrow_drop_down").classes(f"dmr-ud {down}")
        self._updown_switch = switch

    def _build_nav(self) -> None:
        """导航（v3 五组）：一个 ``<nav>``（名字「主导航」），每组「分组文字 + 链接」；「替身开发」在最后一组末尾。

        宽 ≥ 1280 展开、1024–1279 图标栏、< 1024 抽屉：只靠 STYLE_TAG 的媒体查询，链接元素始终只有一份，名字、路由、
        先后都不变。抽屉打开时，焦点在抽屉里任何位置（导航、收进抽屉的顶栏设置、菜单按钮本身）按 Esc 都收起。"""
        with ui.element("nav").classes("dmr-navbar").mark("nav-menu") as menu:
            self._nav_menu = menu
            for index, (gkey, title, items) in enumerate(nav_groups()):
                with ui.element("div").classes(f"dmr-nav-group dmr-nav-group-{gkey}"):
                    ui.label(tr(title)).classes("dmr-nav-group-label").mark(f"nav-group-{gkey}")
                    for position, (key, text, href) in enumerate(items):
                        self._nav_link(key, text, href, group_start=index > 0 and position == 0)
                    if self.engine:  # 引擎模式的两个页面：排在所在组的最后（缺省模式不建）
                        for key, text, href, group in ENGINE_NAV:
                            if group == gkey:
                                self._nav_link(key, text, href, group_start=False)
                    if gkey == DEV_GROUP:
                        self._dev_link = self._nav_link(*DEV_NAV, group_start=False)
                        self._dev_link.set_visibility(False)
        menu.props["aria-label"] = tr(NAV_LABEL)
        menu.on("keydown.esc", self._close_nav_by_key)
        if self._nav_toggle is not None:
            self._nav_toggle.props["aria-controls"] = menu.html_id

    def _nav_link(self, key: str, text: str, href: str, *, group_start: bool) -> ui.link:
        active = key == self.page
        classes = "dmr-nav" + (" dmr-nav-active" if active else "") + (" dmr-nav-group-start" if group_start else "")
        with ui.link(tr(text), href).classes(classes).mark(f"nav-{key}") as link:
            ui.icon(NAV_ICONS.get(key) or ENGINE_NAV_ICONS.get(key, "o_circle")).classes("dmr-nav-icon")
        # 1024–1279 图标栏的悬停提示：原生 title，由浏览器显示与关闭（WCAG 1.4.13 的用户代理例外；不另做悬停层，
        # 免得 Esc 关不掉、指针移上去就消失）。可访问名称仍取自链接文字，title 与它同字。
        link.props["title"] = tr(text)
        if active:
            link.props["aria-current"] = "page"
        return link

    def _toggle_nav(self) -> None:
        self._set_nav_open(not self._nav_open)

    def _close_nav_by_key(self) -> None:
        """抽屉里任何位置按 Esc（G5 N8）：抽屉开着才收起；宽屏下顶栏设置区里的 Esc 什么也不做。
        收起后焦点不能由服务端移回「导航菜单」按钮：那需要在浏览器里调 focus()（run_method 底层就是 run_javascript），
        与「不用 run_javascript / 页面脚本」的结构规则冲突，这一半没有做（见 W3-fix 报告）。"""
        if self._nav_open:
            self._set_nav_open(False)

    def _set_nav_open(self, open_: bool) -> None:
        """窄屏抽屉的展开与收起：只切类名、图标与 aria-expanded（按钮文字始终是「导航菜单」）。"""
        self._nav_open = open_
        if self._nav_menu is None or self._nav_toggle is None:
            return
        if open_:
            self._nav_menu.classes(add="dmr-nav-open")
            self._nav_toggle.classes(add="dmr-nav-toggle-open")
        else:
            self._nav_menu.classes(remove="dmr-nav-open")
            self._nav_toggle.classes(remove="dmr-nav-toggle-open")
        self._nav_toggle.props(f"icon={'close' if open_ else 'menu'} aria-expanded={'true' if open_ else 'false'}")

    def _build_theme_switch(self) -> None:
        """主题三选一（P-10）：一个 role=group 的框（名字「界面主题」），里面三个按钮，名字就是文字（图标 aria-hidden），
        当前项 ``aria-pressed=true`` 并加 ``dmr-theme-current``。按「不改变内核状态的按钮」处理：失联时与全部按钮一起禁用
        （既有规则）。宽度 ≥ 1024 时只显示图标，文字只是在视觉上隐藏（仍在可访问性树里），见 STYLE_TAG。"""
        with ui.element("div").classes("dmr-theme-switch dmr-seg").mark("theme-switch") as box:
            for key, text, dark, icon in THEME_CHOICES:
                button = self.utility_button(tr(text), lambda d=dark: self.choose_theme(d), f"theme-{key}")
                button.props(f"icon={icon} color=dmr-header-text-2").classes("dmr-theme-btn dmr-seg-btn")
                button.props["title"] = tr(text)
                self._theme_buttons[key] = button
        box.props["role"] = "group"
        box.props["aria-label"] = tr(THEME_GROUP_NAME)
        self._show_theme_choice()

    # ------------------------------------------------------------ 偏好：明暗、语言、涨跌色

    def choose_theme(self, dark: bool | None) -> None:
        """操作员点了主题按钮：记进本浏览器会话的偏好，当前页立即换。"""
        set_theme_preference(self.browser_id, dark)
        self._apply_theme(dark)

    def on_theme_change(self, listener: Callable[[], None]) -> None:
        """页面自己随主题重画的部分（K 线图要按主题重建）：主题真的变了才调用。"""
        self._theme_listeners.append(listener)

    def _apply_theme(self, dark: bool | None) -> None:
        changed = dark is not self.theme
        self.theme = dark
        if self._dark is not None:
            self._dark.set_value(dark)
        self._show_theme_choice()
        if changed:
            self._notify(self._theme_listeners, "主题切换后重画出错")

    def _show_theme_choice(self) -> None:
        for key, _, dark, _ in THEME_CHOICES:
            button = self._theme_buttons.get(key)
            if button is None:
                continue
            current = dark is self.theme
            button.props(f"aria-pressed={'true' if current else 'false'}")
            if current:
                button.classes(add="dmr-theme-current dmr-seg-current")
            else:
                button.classes(remove="dmr-theme-current dmr-seg-current")

    def choose_locale(self, code: str) -> None:
        """切换界面语言：记进本浏览器会话的偏好，整页重载（所有文字按新语言重建）。"""
        chosen = prefs.set_locale(self.browser_id, code)
        if chosen != self.locale:
            ui.navigate.reload()

    def choose_updown(self, value: str) -> None:
        """切换涨跌色习惯：记进偏好，当前页立即生效（body 类名 + 登记的重画）。"""
        self._apply_updown(prefs.set_updown(self.browser_id, value))

    def on_updown_change(self, listener: Callable[[], None]) -> None:
        """页面自己随涨跌色重画的部分（画布不认 CSS 变量，例如 K 线）：习惯真的变了才调用。"""
        self._updown_listeners.append(listener)

    def _apply_updown(self, value: str) -> None:
        changed = value != self.updown
        self.updown = value
        if self._body_query is not None:
            if value == prefs.UPDOWN_CN:
                self._body_query.classes(add=UPDOWN_CLASS)
            else:
                self._body_query.classes(remove=UPDOWN_CLASS)
        if self._updown_switch is not None:
            self._updown_switch.set_value(value)
        if changed:
            self._notify(self._updown_listeners, "涨跌色切换后重画出错")

    @staticmethod
    def _notify(listeners: list[Callable[[], None]], what: str) -> None:
        for listener in listeners:
            try:
                listener()
            except Exception:  # noqa: BLE001 - 一个区块画错了不能拖垮切换
                log.exception(what)

    # ------------------------------------------------------------ 按钮

    def utility_button(self, text: str, handler: Callable[[], Awaitable[None] | None], marker: str, *,
                       extra_enabled: Callable[[], bool] | None = None) -> ui.button:
        """不改变内核状态的按钮（刷新、退出、加载更多、界面偏好）：失联时同样禁用。

        建好就按当前链路与 ``extra_enabled`` 设一次启用状态（与弹窗按钮同一做法），不等第一个刷新周期：例如强制接管的
        「确认接管」在口令为空时一出现就是禁用的。之后每个刷新周期重算。"""
        button = ui.button(text, on_click=handler).props("flat dense no-caps").mark(marker)
        check = extra_enabled or (lambda: True)
        self._utility.append((button, check))
        try:
            button.enabled = utility_enabled(self.controller.link.status) and bool(check())
        except Exception:  # noqa: BLE001 - 判定依赖的元素还没建好：留给第一个刷新周期
            log.debug("utility button %s: initial state deferred to the first tick", marker)
        return button

    def forget_buttons(self, buttons: list[ui.button]) -> None:
        """弹窗关闭时，把它里面的按钮从「失联即禁用」的名单里去掉（元素已删除，不能再更新）。"""
        gone = {id(b) for b in buttons}
        self._utility = [(b, f) for (b, f) in self._utility if id(b) not in gone]

    def _build_seat(self) -> None:
        with ui.row().classes("items-center gap-2 dmr-seat-bar").mark("seat-bar"):
            ui.label(tr("操作席位")).classes("dmr-hint")
            for action, text in (("acquire", N_("申请席位")), ("release", N_("释放席位")), ("force", N_("强制接管"))):
                handler = self._seat_force_dialog if action == "force" else (lambda a=action: self._seat_call(a))
                button = self.utility_button(tr(text), handler, f"btn-seat-{action}").props(remove="flat")
                if action == "force":  # 次要·危险：红色描边 + 粗体
                    button.props("outline color=dmr-danger-text").classes("dmr-btn-danger")
                else:  # 次要：描边
                    button.props("outline color=dmr-action-text")
                button.set_visibility(False)
                self._seat_buttons[action] = button
            self._seat_message = kit.kernel_text(ui.label("").classes("dmr-hint dmr-seat-message dmr-kernel-text").mark("seat-message"))
            self._seat_message.props["role"] = "status"

    async def _seat_call(self, action: str, password: str | None = None) -> bool:
        outcome = await self.actions.seat(action, password=password)
        if self._seat_message is not None:
            self._seat_message.set_text("" if outcome.ok else outcome.text)
        await self._tick()
        return outcome.ok

    async def _seat_force_dialog(self) -> None:
        with self.body:
            dialog = ui.dialog().props("persistent")
        mine: list[ui.button] = []

        def close() -> None:
            self.forget_buttons(mine)
            dialog.close()
            dialog.delete()

        async def confirm() -> None:
            if await self._seat_call("force", password=password.value):
                close()
            else:
                message.set_text(self._seat_message.text if self._seat_message else "")

        with dialog, ui.card().classes("dmr-dialog").mark("dlg-seat-force"):
            ui.label(tr("强制接管席位")).classes("dmr-h2")
            ui.label(tr("对方会话将失去席位并变为只读；需要重新输入口令，操作会写入操作日志。")).classes("dmr-hint")
            password = ui.input(tr("口令"), password=True).props("autocomplete=off").mark("seat-password")
            message = kit.kernel_text(ui.label("").classes("dmr-reason dmr-kernel-text").mark("seat-force-message"))
            message.props["role"] = "alert"
            with ui.row():
                confirm_button = self.utility_button(tr("确认接管"), confirm, "seat-force-confirm",
                                                     extra_enabled=lambda: bool(password.value))
                confirm_button.props(remove="flat dense").props("unelevated color=dmr-danger text-color=dmr-on-danger")
                confirm_button.classes("dmr-btn-danger")  # 危险：红底 + 内侧底边粗条 + 粗体
                with_icon(confirm_button, DANGER_ICON)  # P-93：前置图标，名字仍是「确认接管」
                mine.append(confirm_button)
                ui.button(tr("取消"), on_click=close).props("flat no-caps color=dmr-action-text").mark("seat-force-cancel")
        dialog.open()

    def add_updater(self, updater: Callable[[], None]) -> None:
        self._updaters.append(updater)

    def add_poller(self, poller: Callable[[], Awaitable[object]]) -> None:
        """页面自己的定时拉取（比如名单页的 /watchlist）：与统一的拉取同一个节奏。"""
        self._pollers.append(poller)

    # ------------------------------------------------------------ 页头、新鲜度与告警

    def page_header(self, title: str, subtitle: str | None = None, *, parts: Sequence[str] | None = None,
                    icon: str | None = None) -> kit.PageHeader:
        """本页的统一页头（``kit.page_header``），放在正文最前面；外壳在每个刷新周期写「更新于 N 秒前」，超过
        3 个拉取周期或失联时转琥珀色。``parts``：新鲜度看哪几部分数据（默认本页的 ``parts``；页面自己拉的数据——
        比如统计页的 ``stats``——也可以列进来，取其中最旧的一次成功拉取）。"""
        with self.body:
            header = kit.page_header(title, subtitle, icon=icon, marker="page-header")
        header.root.move(target_index=0)
        self._page_header = header
        self._fresh_parts = tuple(parts) if parts is not None else self.parts
        self._update_freshness()
        return header

    def _update_freshness(self) -> None:
        header = self._page_header
        if header is None:
            return
        age, stale = freshness(self.controller.fetched_ms, self._fresh_parts, now_ms=self.console.clock.now_ms(),
                               poll_s=self.console.config.poll_interval_s)
        header.set_updated(freshness_text(age), stale=stale or (age is not None and self.controller.link.status.lost))

    def mark_alerts_seen(self) -> None:
        """把当前最新一条告警记为已读（告警铃清零）。操作日志页显示告警分区时调用；``/oplog?section=alerts`` 下外壳自动调用。"""
        newest = newest_alert_id(self.controller.alerts)
        if newest is not None:
            prefs.mark_alerts_seen(self.browser_id, str(newest))
        self._update_bell()

    def new_alert_count(self) -> int:
        return len(new_alerts(self.controller.alerts, prefs.alerts_seen(self.browser_id)))

    def _viewing_alerts(self) -> bool:
        return self.page == "oplog" and self.query.get("section") == "alerts"

    def _client_connected(self) -> bool:
        client = self._client
        return client is not None and client.has_socket_connection

    def _update_bell(self) -> None:
        if self._bell is None or self._bell_count is None:
            return
        fresh = new_alerts(self.controller.alerts, prefs.alerts_seen(self.browser_id))
        count = len(fresh)
        self._bell_count.set_text("99+" if count > 99 else str(count))
        self._bell_count.set_visibility(count > 0)
        tone = bell_tone(fresh)
        if tone != self._bell_tone:
            self._bell_count.classes(remove=f"dmr-bell__count--{self._bell_tone}", add=f"dmr-bell__count--{tone}")
            self._bell_tone = tone
        self._label_bell(count)

    def _label_bell(self, count: int) -> None:
        if self._bell is None:
            return
        name = trn("告警：{n} 条新告警", count).format(n=count) if count else tr("告警：没有新告警")
        self._bell.props["aria-label"] = name
        self._bell.props["title"] = name
        if count:
            self._bell.classes(add="dmr-bell--new")
        else:
            self._bell.classes(remove="dmr-bell--new")

    def _update_topbar(self, bar: StatusBar) -> None:
        controller = self.controller
        if self._link_dot is not None:
            if controller.link.status.lost:
                self._link_dot.set("danger", tr("与内核失联"))
            elif bar.has_data:
                self._link_dot.set("ok", tr("内核连接正常"))
            else:
                self._link_dot.set("unknown", tr("正在连接内核"))
            self._link_dot.root.props["title"] = self._link_dot.label.text
        account = controller.state.get("account") if isinstance(controller.state, Mapping) else None
        known = isinstance(account, Mapping) and account.get("known") is not False
        for key, label in self._account.items():
            label.set_text(fmt_money(account.get(key)) if known and isinstance(account, Mapping) else DASH)
        if self._account_box is not None:
            if bar.stale:
                self._account_box.classes(add="dmr-acct--stale")
            else:
                self._account_box.classes(remove="dmr-acct--stale")
        if self._seat_pill is not None:
            chip = bar.chip("seat")
            text = tr("席位：{state}").format(state=chip.text)
            self._seat_pill.set_text(text)
            self._seat_pill.set_tone(chip.tone)
            self._seat_pill.root.props["title"] = text

    # ------------------------------------------------------------ 启动

    def start(self) -> None:
        """页面搭好之后调用：登记在线页面、启动拉取与刷新两个定时器。"""
        self.controller.attach()
        client = ui.context.client
        self._client = client
        client.on_delete(self.controller.detach)
        self._guard_reconnect(client)
        ui.timer(self.console.config.poll_interval_s, self._localized(self._poll))
        ui.timer(self.console.config.tick_s, self._localized(self._tick))

    def _localized(self, job: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[None]]:
        """定时任务的入口：先把当前语言设成本页的语言，再跑（纯逻辑模块里的 ``tr`` 因此按本页语言出字）。"""
        async def run() -> None:
            token = use_locale(self.locale)
            try:
                await job()
            finally:
                reset_locale(token)
        return run

    # ------------------------------------------------------------ 断线重连（P-91）

    def _guard_reconnect(self, client: Client) -> None:
        """按页面客户端登记断开与重连，并把它的界面事件入口包一层：重连后的作废窗口内到达的事件直接丢弃。

        NiceGUI 的 ``_on_event`` 经 ``client.handle_event(msg)`` 分派事件；连接处理器（同步函数）在服务端的 connect 处理里、
        回 CONNECT 应答之前执行，而浏览器收到应答后才补发缓冲，所以补发的事件一定落在窗口里。
        包装里先设本页语言再投递（v3）：事件回调与它创建的任务都按本页语言出字；作废判定与 v2 相同。"""
        client.on_disconnect(self._reconnect.disconnected)
        client.on_connect(self._browser_connected)
        deliver = client.handle_event

        def handle_event(msg: dict) -> None:
            token = use_locale(self.locale)
            try:
                if self._reconnect.allow():
                    deliver(msg)
                else:
                    self._drop_event(client, msg)
            finally:
                reset_locale(token)

        client.handle_event = handle_event  # type: ignore[method-assign]

    def _browser_connected(self) -> None:
        if self._reconnect.connected():
            log.warning("browser reconnected: UI events are discarded for %.1f s", self._reconnect.window_s)
            token = use_locale(self.locale)
            try:
                self._show_reconnect_notice()
            finally:
                reset_locale(token)

    def _drop_event(self, client: Client, msg: dict) -> None:
        """只记事件类型与元素编号，不记参数（参数里可能有输入框的值，例如口令）。"""
        element = client.elements.get(msg.get("id"))
        listener = getattr(element, "_event_listeners", {}).get(msg.get("listener_id"))
        log.warning("discarded UI event after reconnect: type=%s element=%s", getattr(listener, "type", "?"), msg.get("id"))
        self._show_reconnect_notice()

    def _show_reconnect_notice(self) -> None:
        if self._reconnect_notice is not None:
            self._reconnect_notice.set_text(tr(RECONNECT_NOTICE))

    # ------------------------------------------------------------ 定时

    async def _poll(self) -> None:
        if self._leaving:
            return
        await self.controller.refresh_if_due(self.poll_parts, max_age_s=self.console.config.poll_interval_s * 0.8)
        for poller in self._pollers:
            await poller()
        await self._tick()

    async def _tick(self) -> None:
        """一个刷新周期。失联时的按钮禁用（工具按钮循环）与页面 updaters 是安全相关的步骤，顺序与 v2 相同；只管显示的
        步骤（偏好同步、状态条、顶栏、告警已读、告警铃、页头新鲜度）各自隔离（``_display``）：任何一步抛异常只记日志，
        不会跳过禁用与 updaters。v3 新增的顶栏、告警已读、告警铃、新鲜度排在 updaters 之后（独立安全审查 F1）。"""
        if self._leaving:
            return
        self._display("偏好同步", self._follow_preferences)
        controller = self.controller
        if controller.session_invalid or controller.closed:
            await self._leave_expired()
            return
        bar = self._display("状态条", self._update_statusbar)
        self._mark_lost(controller.link.status.lost)
        link_ok = utility_enabled(controller.link.status)
        for button, extra in self._utility:
            button.enabled = link_ok and extra()
        self._update_seat()
        if self._dev_link is not None:
            self._dev_link.set_visibility(controller.env_hint == "standin")
        if controller.state is not None and utility_enabled(controller.link.status):
            await self.actions.renew_if_due()  # 持有席位时按租约的一半续租
        if self._errors is not None:
            self._errors.set_text(tr(PART_SEPARATOR).join(
                tr(PART_ERROR).format(part=tr(PART_NAMES.get(p, p)), error=controller.errors[p])
                for p in self.parts if p in controller.errors))
        if self._reconnect_notice is not None:
            self._reconnect_notice.set_text(tr(RECONNECT_NOTICE) if self._reconnect.notice_visible() else "")
        for updater in self._updaters:
            try:
                updater()
            except Exception:  # noqa: BLE001 - 一个区块画错了不能拖垮整页的刷新
                log.exception("页面更新出错")
        if bar is not None:
            self._display("顶栏", lambda: self._update_topbar(bar))
        if self._viewing_alerts() and controller.loaded("alerts") and self._client_connected():
            self._display("告警已读", self.mark_alerts_seen)  # 正在看告警分区（页面还连着；离开后旧页面在被回收前不再记已读）
        self._display("告警铃", self._update_bell)
        self._display("页头新鲜度", self._update_freshness)
        self._display("引擎链路", self._update_engine_link)
        self._display("部署模式", self._follow_mode)

    @staticmethod
    def _display(what: str, step: Callable[[], Any]) -> Any:
        """跑一个只管显示的步骤；出错只记日志并返回 None，不打断刷新周期里其后的失联禁用与页面更新。"""
        try:
            return step()
        except Exception:  # noqa: BLE001 - 显示出错不能拖垮失联禁用（安全审查 F1）
            log.exception("界面显示步骤出错：%s", what)
            return None

    def _follow_preferences(self) -> None:
        """同一浏览器的另一个标签页改了主题（P-10）或涨跌色习惯：这一页跟上。"""
        wanted = theme_preference(self.browser_id)
        if wanted is not self.theme:
            self._apply_theme(wanted)
        updown = prefs.updown_for(self.browser_id)
        if updown != self.updown:
            self._apply_updown(updown)

    def _update_statusbar(self) -> StatusBar:
        bar = self.controller.status_bar()
        self.statusbar.update(bar)
        return bar

    def _mark_lost(self, lost: bool) -> None:
        """按已有的链路失联状态给正文容器切 dmr-lost：表格行与图表容器叠斜纹、加虚线框（纯样式，数据与文字不动）。"""
        if lost == self._lost_marked:
            return
        self._lost_marked = lost
        if lost:
            self.body.classes(add="dmr-lost")
        else:
            self.body.classes(remove="dmr-lost")

    def _update_engine_link(self) -> None:
        """引擎模式（§6.2）：引擎失联或读不到账本时状态条标红、正文最上面写那句话、正文加过期样式（表格照常显示最后一次的数据）；
        链路恢复后撤掉。缺省模式什么也不做。"""
        if EV.is_engine(self.controller.state, self.controller.env_hint):
            state = self.controller.state
            bad = EV.engine_link_bad(state)
            if bad != self._engine_bad:
                self._engine_bad = bad
                for element, name in ((self.statusbar.root, "dmr-eng-lost"), (self.body, "dmr-eng-stale")):
                    if element is None:
                        continue
                    if bad:
                        element.classes(add=name)
                    else:
                        element.classes(remove=name)
            if self._engine_notice is not None:
                notice = EV.engine_link_notice(state, tz=self.console.tz)
                self._engine_notice.set_text(notice or "")
                self._engine_notice.set_visibility(bool(notice))

    def _follow_mode(self) -> None:
        """构建时的模式（缺省 / 引擎）和现在的不一样（内核换了模式重启）：整页重载，按新模式重搭状态条和导航。只重载一次。"""
        if self._mode_reload or self._leaving:
            return
        if EV.is_engine(self.controller.state, self.controller.env_hint) != self.engine:
            self._mode_reload = True
            log.warning("deployment mode changed (engine=%s): reloading the page", not self.engine)
            ui.navigate.reload()

    def _update_seat(self) -> None:
        wanted = O.seat_actions(self.controller.state)
        for action, button in self._seat_buttons.items():
            button.set_visibility(action in wanted)

    async def refresh_now(self) -> None:
        await self.controller.refresh(self.poll_parts)
        await self._tick()

    # ------------------------------------------------------------ 离开

    async def _leave_expired(self) -> None:
        self._leaving = True
        service = self.console.service
        if self.controller.session_invalid and service.session_for(self.browser_id) is self.session:
            await service.end_session(self.browser_id)  # 令牌已死：只在本地忘掉
        ui.navigate.to(f"{LOGIN_PATH}?m=expired")

    async def _logout(self) -> None:
        if self._leaving:
            return
        self._leaving = True
        outcome = await self.console.service.logout(self.browser_id)
        ui.navigate.to(f"{LOGIN_PATH}?m={'bye' if outcome.confirmed else 'bye_unconfirmed'}")


def enter(console: ConsoleUi, *, page: str, parts: tuple[str, ...]) -> Union[Shell, RedirectResponse]:
    """每个已登录页面的入口：先按本浏览器会话的偏好设当前语言；没有有效会话就送去登录页；否则搭好外壳。"""
    browser_id = console.browser_id()
    locale = prefs.locale_for(browser_id)
    use_locale(locale)  # 本次建页（这个请求的上下文）里的 tr() 都按这个语言
    session = console.service.session_for(browser_id)
    controller = console.service.controller_for(browser_id) if session is not None else None
    if browser_id is None or session is None or controller is None:
        return RedirectResponse(LOGIN_PATH)
    shell = Shell(console, browser_id, session, controller, page=page, parts=parts, locale=locale, query=_request_query())
    shell.build()
    return shell

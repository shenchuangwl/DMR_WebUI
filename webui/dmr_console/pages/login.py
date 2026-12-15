"""登录页：用户名、口令 → 内核登录接口；令牌只存服务端，浏览器拿到的只是签名 Cookie 里的随机编号。

内核失联（连不上、超时）时登录按钮禁用，并显示统一的失联提示；替身环境在这里同样醒目标注。

v3 版面：宽屏左右两栏——左侧品牌栏（产品名、一句说明、环境徽标、三条要点），右侧登录卡（右上角语言切换）；
窄屏（< 900）改单栏，品牌栏缩成卡片上方的一条。失联横幅在页顶通栏。「用户名」「口令」「登录」与既有提示文字、``.mark`` 不变。
语言切换写 ``prefs.set_locale`` 后整页重载；登录页的语言切换不依赖内核，失联时也可用（只有登录按钮受失联限制）。
"""
from __future__ import annotations

import logging

from fastapi.responses import RedirectResponse
from nicegui import ui

from dmr_console import engineviews as EV
from dmr_console import prefs
from dmr_console.app import TITLE, ConsoleUi
from dmr_console.components import kit
from dmr_console.components.statusbar import ENGINE_LOGIN_BANNER, ENGINE_LOGIN_TEXT, StatusBarView
from dmr_console.components.theme import STYLE_TAG
from dmr_console.i18n import HTML_LANG, LOCALE_NAMES, LOCALES, N_, reset_locale, tr, use_locale
from dmr_console.pages.shell import LOGIN_MESSAGES, apply_document, theme_preference
from dmr_console.state import Banner, build_status_bar, utility_enabled

log = logging.getLogger(__name__)

TAGLINE = N_("加密货币合约量化策略控制台")
INTRO = N_("实时查看运行状态、持仓与风险余量，复盘逐笔交易；所有操作经内核校验并留痕。")
FEATURES = (("o_monitor_heart", N_("运行状态、链路与风控余量一屏可见")),
            ("o_shield", N_("操作席位、二次确认与失联保护")),
            ("o_receipt_long", N_("逐笔交易、统计与操作日志可追溯")))
FOOTNOTE = N_("控制台只经本机回环地址访问内核，不保存口令。")


def register(console: ConsoleUi) -> None:
    @ui.page("/login", title=f"登录 · {TITLE}")
    def login_page(m: str | None = None):
        browser_id = console.browser_id()
        locale = prefs.locale_for(browser_id)
        use_locale(locale)
        if console.service.session_for(browser_id) is not None:
            return RedirectResponse("/")  # 已经登录：直接进总览
        probe = console.probe
        view = StatusBarView()
        state = {"busy": False}

        ui.add_head_html(STYLE_TAG)
        apply_document(locale, prefs.updown_for(browser_id))
        ui.page_title(tr("登录 · {title}").format(title=tr(TITLE)))
        ui.dark_mode(theme_preference(browser_id))  # P-10：这个浏览器选过的明暗（退出后回到登录页也保持）；没选过即跟随系统
        with ui.element("div").classes("dmr-login-page"):
            with ui.column().classes("w-full gap-0 dmr-login-alerts"):
                view.build_banners()
            with ui.element("div").classes("dmr-login-shell"):
                with ui.element("section").classes("dmr-login-brand") as brand:
                    with ui.element("div").classes("dmr-login-brand__top"):
                        with ui.element("span").classes("dmr-brand-mark dmr-brand-mark--lg") as mark:
                            ui.icon("o_candlestick_chart").classes("dmr-brand-mark__icon")
                        mark.props["aria-hidden"] = "true"
                        ui.label(tr(TITLE)).classes("dmr-login-brand__name")
                    ui.label(tr(TAGLINE)).classes("dmr-login-brand__tagline")
                    ui.label(tr(INTRO)).classes("dmr-login-brand__intro")
                    view.build_env()  # 环境徽标：替身 / 实盘（与外壳顶栏同一元素与文字）
                    with ui.element("ul").classes("dmr-login-features"):
                        for icon, text in FEATURES:
                            with ui.element("li").classes("dmr-login-feature"):
                                ui.icon(icon).classes("dmr-login-feature__icon")
                                ui.label(tr(text)).classes("dmr-login-feature__text")
                    ui.label(tr(FOOTNOTE)).classes("dmr-login-brand__foot")
                brand.props["aria-label"] = tr(TITLE)
                with ui.element("section").classes("dmr-login-main"):
                    with ui.element("div").classes("dmr-login-toolbar"):
                        switch = kit.segmented([(code, LOCALE_NAMES[code]) for code in LOCALES], value=locale,
                                               label=tr("界面语言"), on_change=lambda code: choose_locale(code),
                                               marker="locale")
                        switch.root.classes("dmr-locale-switch")
                        for code, lang_button in switch.buttons.items():
                            lang_button.props["lang"] = HTML_LANG[code]
                    with ui.column().classes("items-stretch dmr-login dmr-login-card gap-3"):
                        ui.label(tr(TITLE)).classes("dmr-title text-h5 dmr-login-title")
                        ui.label(tr("使用操作员账号登录")).classes("dmr-login-sub")
                        notice = ui.label(tr(LOGIN_MESSAGES[m]) if m in LOGIN_MESSAGES else "").classes(
                            "dmr-hint dmr-login-notice").mark("login-notice")
                        notice.props["role"] = "status"
                        username = ui.input(tr("用户名")).props("outlined dense autofocus autocomplete=username").mark("login-user")
                        password = ui.input(tr("口令"), password=True, password_toggle_button=True).props(
                            "outlined dense autocomplete=current-password").mark("login-password")
                        error = kit.kernel_text(ui.label("").classes("dmr-login-error dmr-kernel-text").mark("login-error"))
                        error.props["role"] = "alert"
                        button = ui.button(tr("登录")).props("no-caps unelevated color=dmr-action text-color=dmr-on-action").classes(
                            "dmr-login-submit").mark("login-submit")  # 主要，通栏

        def choose_locale(code: str) -> None:
            if prefs.set_locale(browser_id, code) != locale:
                ui.navigate.reload()

        def refresh_view() -> None:
            bar = build_status_bar(None, probe.link.status, now_ms=console.clock.now_ms(), fetched_ms=None, tz=console.tz,
                                   env_hint=probe.env)
            if EV.is_engine(None, probe.env):  # P4 §6.4：引擎模式的环境徽标（登录后外壳再显示演练 / 真实）
                view.update_banners(bar.banners + (Banner(ENGINE_LOGIN_BANNER, tr(ENGINE_LOGIN_TEXT), "warn"),))
            else:
                view.update_banners(bar.banners)
            button.enabled = utility_enabled(probe.link.status) and not state["busy"]

        async def submit() -> None:
            if state["busy"]:
                return
            state["busy"] = True
            refresh_view()
            try:
                outcome = await console.service.login(browser_id or "", username.value or "", password.value or "")
            finally:
                state["busy"] = False
                password.value = ""  # 口令不在页面上多留一刻
            if outcome.ok:
                error.set_text("")
                ui.navigate.to("/")
                return
            if outcome.unreachable:
                probe.link.record_failure(outcome.detail or outcome.message, "connect")
            error.set_text(outcome.message)
            refresh_view()

        async def probe_kernel() -> None:
            token = use_locale(locale)
            try:
                await probe.check()
                refresh_view()
            finally:
                reset_locale(token)

        async def submit_localized() -> None:
            token = use_locale(locale)
            try:
                await submit()
            finally:
                reset_locale(token)

        button.on_click(submit_localized)
        password.on("keydown.enter", submit_localized)
        username.on("keydown.enter", submit_localized)
        refresh_view()
        ui.timer(console.config.poll_interval_s, probe_kernel)

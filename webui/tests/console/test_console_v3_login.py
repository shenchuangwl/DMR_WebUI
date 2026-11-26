"""v3 登录页（W1-B）：品牌双栏、环境徽标进品牌栏、语言切换（整页重载、``<html lang>``、标签页标题）、既有标记与文字不变。

只新增用例：登录流程、失联禁用登录按钮、提示文字等既有断言仍在 ``test_console_pages_login.py``。
"""
from __future__ import annotations

from console_kit import FakeKernelClient, lost
from ui_kit import PASSWORD, running_console


def _children(element) -> list:
    return list(element.default_slot.children)


def _html_lang(h) -> str:
    from nicegui.elements.query import QueryElement

    (query,) = [e for e in h.user.client.elements.values() if isinstance(e, QueryElement) and e.props["selector"] == "html"]
    return query.props["props"]["lang"]


async def test_the_login_page_has_a_brand_column_with_the_environment_badge_and_keeps_its_form():
    async with running_console() as h:
        await h.open_login()
        await h.wait_until(lambda: h.has("banner-standin"), "替身环境徽标")
        env = h.element("env-badge")
        assert h.element("banner-standin") in _children(env) and h.text("banner-text-standin") == "替身环境 · 非真实交易"
        assert "dmr-login-brand" in env.parent_slot.parent.classes  # 环境徽标在品牌栏
        card = h.element("login-submit").parent_slot.parent
        assert {"dmr-login", "dmr-login-card"} <= set(card.classes)
        title = _children(card)[0]
        assert title.text == "DMR 控制台" and "dmr-login-title" in title.classes  # 既有卡片标题照旧
        assert h.element("login-user").props["label"] == "用户名" and h.element("login-password").props["label"] == "口令"
        assert h.text("login-submit") == "登录" and h.element("login-error").props["role"] == "alert"
        assert _html_lang(h) == "zh-CN" and h.user.client.title == "登录 · DMR 控制台"
        assert h.element("locale").props["aria-label"] == "界面语言"
        assert [h.element(f"locale-{c}").props["aria-pressed"] for c in ("zh-CN", "en-US")] == ["true", "false"]
        assert h.element("locale-zh-CN").props["lang"] == "zh-CN" and h.element("locale-en-US").props["lang"] == "en-US"


async def test_switching_the_login_page_to_english_and_signing_in_keeps_english():
    async with running_console() as h:
        await h.open_login()
        h.click("locale-en-US")
        await h.wait_until(lambda: h.has("login-submit") and h.text("login-submit") == "Sign in", "登录页按英文重建")
        assert h.element("login-user").props["label"] == "Username" and h.element("login-password").props["label"] == "Password"
        assert _html_lang(h) == "en-US" and h.user.client.title == "Sign in · DMR Console"
        assert h.element("locale-en-US").props["aria-pressed"] == "true"
        h.user.find(marker="login-user").type("admin")
        h.user.find(marker="login-password").type(PASSWORD)
        h.user.find(marker="login-submit").click()
        await h.wait_until(lambda: h.has("nav-overview") and h.text("nav-overview") == "Overview", "进总览，仍是英文")
        assert h.text("operator-name") == "Operator: admin"


async def test_login_notices_follow_the_language():
    async with running_console() as h:
        await h.open_login()
        h.click("locale-en-US")
        await h.wait_until(lambda: h.has("login-submit") and h.text("login-submit") == "Sign in", "英文")
        await h.user.open("/login?m=bye")
        await h.wait_until(lambda: h.has("login-notice") and h.text("login-notice") == "You have signed out.", "提示是英文")


async def test_the_language_switch_works_while_the_kernel_is_unreachable_but_login_stays_disabled():
    api = FakeKernelClient()
    api.set("health", lost("connect"))
    async with running_console(api) as h:
        await h.open_login()
        await h.wait_until(lambda: h.has("banner-lost") and not h.enabled("login-submit"), "失联：登录按钮禁用")
        assert h.element("banner-lost") in _children(h.element("banners"))  # 失联横幅在页顶通栏
        assert h.enabled("locale-en-US")
        h.click("locale-en-US")
        await h.wait_until(lambda: h.has("login-submit") and h.text("login-submit") == "Sign in", "照样能切到英文")
        await h.wait_until(lambda: h.has("banner-lost") and not h.enabled("login-submit"), "英文页上仍是失联：登录按钮禁用")

"""引擎模式的外壳（P4 接口约定 §6.2、§6.3、§6.4 导航，§9.1 C2）：状态条的字段表、横幅、引擎失联 / 读不到账本时的三样，
导航里的两个新链接，运行中模式变了就整页重载；缺省模式下两个新地址只显示一句说明、导航没有新链接、操作请求不带 ``timeout_s``。

页面跑在 NiceGUI 的用户模拟里（无浏览器、无网络），内核换成 ``console_kit`` 的假客户端。
"""
from __future__ import annotations

from console_kit import START_MS, EngineFakeKernelClient, make_engine_state, make_state
from ui_kit import running_console

ENGINE_HEALTH = {"status": "ok", "env": "engine", "version": "0.1.0", "time_ms": START_MS}
SEAT_MINE = {"holder_session_id": "sess-1", "holder_operator": "admin", "lease_until_ms": None, "mine": True}
ALL_OPS = ("start", "stop", "switch", "switch_confirm", "switch_cancel", "partial_close", "close_one", "close_all", "abort")


def allowed_all() -> dict:
    return {k: {"allowed": True, "reason": "", "needs_live_read": False, "note": ""} for k in ALL_OPS}


def engine_api(state: dict | None = None) -> EngineFakeKernelClient:
    api = EngineFakeKernelClient()
    api.set("health", ENGINE_HEALTH)
    api.set("state", state if state is not None else make_engine_state(seat=SEAT_MINE, allowed=allowed_all()))
    return api


async def login_engine(h) -> None:
    """登录后等到引擎模式的外壳搭好（第一次拉到 /state 之前外壳按缺省模式搭，拉到之后整页重载一次）。"""
    await h.login()
    await h.wait_until(lambda: h.has("chip-engine_mode"), "引擎模式的状态条")
    await h.wait_until(lambda: h.text("chip-engine_mode") == "演练", "引擎模式一格有值")


def classes_of(h, marker: str) -> list[str]:
    return list(h.element(marker).classes)


# ------------------------------------------------------------------ 状态条（TV-41）与横幅

async def test_engine_status_bar_shows_the_five_tv41_items_and_the_dry_banner():
    async with running_console(engine_api()) as h:
        await login_engine(h)
        # TV-41：演练或真实、开仓闸、总杠杆、已用名额、引擎心跳
        assert h.text("chip-engine_mode") == "演练"
        assert h.text("chip-gate") == "已停止开仓"
        assert h.text("chip-leverage") == "0.85 / 10.00 倍"
        assert h.text("chip-slots") == "2 / 30"
        assert h.text("chip-engine_link") == "5 秒前"
        # 缺省模式才有的格子不建（引擎模式用另一套 16 项）
        for key in ("risk", "unprotected", "stream", "env"):
            assert not h.has(f"chip-{key}"), key
        assert h.text("chip-me") == "dev1 · 项目总开发师"
        # 环境类横幅放进顶栏环境徽标的容器
        assert h.text("banner-text-engine_dry") == "演练：不发真实订单"
        badge = h.element("env-badge")
        assert any(e.id == h.element("banner-engine_dry").id for e in badge.descendants())
        # 链路正常：状态条不标红、正文不加过期样式、正文顶上那一行隐藏
        assert "dmr-eng-lost" not in classes_of(h, "statusbar")
        assert not h.has("engine-notice")  # 隐藏的元素用户模拟找不到


async def test_login_page_badge_says_engine_mode_without_claiming_dry_live_or_unknown():
    """§6.4 /login：登录前只有 /health.env，徽标写「引擎模式」并说明登录后才显示演练 / 真实（C2-R1）。"""
    async with running_console(engine_api()) as h:
        await h.open_login()
        await h.wait_until(lambda: h.has("banner-engine_env"), "登录页的引擎模式徽标")
        assert h.text("banner-text-engine_env") == "引擎模式：登录后显示演练还是真实交易"
        badge = h.element("env-badge")
        assert h.element("banner-engine_env") in list(badge.default_slot.children)  # 进环境徽标容器，不进通栏告警区
        assert "dmr-banner-warn" in h.element("banner-engine_env").classes
        for key in ("engine_unknown", "engine_dry", "engine_live", "standin", "live", "lost"):
            assert not h.has(f"banner-{key}"), key
        assert h.enabled("login-submit")


async def test_live_mode_banner_is_danger_text():
    state = make_engine_state(seat=SEAT_MINE, allowed=allowed_all(), engine={"mode": "live"})
    async with running_console(engine_api(state)) as h:
        await h.login()
        await h.wait_until(lambda: h.has("chip-engine_mode") and h.text("chip-engine_mode") == "真实", "真实模式")
        assert h.text("banner-text-engine_live") == "真实交易"
        assert not h.has("banner-engine_dry")


# ------------------------------------------------------------------ 引擎失联、读不到账本（§6.2 的三样）

async def test_engine_lost_marks_the_status_bar_the_body_and_shows_the_notice_then_recovers():
    api = engine_api()
    async with running_console(api) as h:
        await login_engine(h)
        lost = make_engine_state(seat=SEAT_MINE, allowed=allowed_all(),
                                 engine={"link": "lost", "heartbeat_ms": START_MS - 125_000, "heartbeat_age_ms": 125_000})
        api.set("state", lost)
        h.advance(1)
        await h.wait_until(lambda: h.visible("engine-notice"), "正文顶上出现失联提示")
        assert h.text("engine-notice") == "引擎失联，以下是最后一次记录（最后心跳 2025-10-09 15:51:15）"
        assert "dmr-eng-lost" in classes_of(h, "statusbar")  # ① 状态条标红
        body = h.element("engine-notice").parent_slot.parent  # 提示就在正文容器里
        assert "dmr-body" in body.classes and "dmr-eng-stale" in body.classes  # ③ 正文加过期样式
        first, second = body.default_slot.children[:2]
        assert "page-header" in first._markers  # noqa: SLF001 - 第一个是页头（外壳把页头放在正文最前）
        assert second.id == h.element("engine-notice").id  # ② 页头之后紧接着就是那一行（各页正文的最上面）
        assert h.text("chip-engine_link") == "失联 2 分 6 秒"  # 时钟往前推了 1 秒
        assert h.text("banner-text-engine_lost") == "引擎失联"
        # 恢复：三样都撤掉
        api.set("state", make_engine_state(seat=SEAT_MINE, allowed=allowed_all()))
        h.advance(1)
        await h.wait_until(lambda: not h.has("engine-notice"), "链路恢复后提示隐藏")
        assert "dmr-eng-lost" not in classes_of(h, "statusbar")
        assert "dmr-eng-stale" not in body.classes
        assert not h.has("banner-engine_lost")


async def test_engine_ledger_missing_shows_its_own_notice():
    state = make_engine_state(seat=SEAT_MINE, allowed=allowed_all(),
                              engine={"link": "missing", "reason": "引擎账本文件不存在：/tmp/x.db"})
    async with running_console(engine_api(state)) as h:
        await h.login()
        await h.wait_until(lambda: h.has("engine-notice") and h.visible("engine-notice"), "读不到账本的提示")
        assert h.text("engine-notice") == "读不到引擎账本，以下各表可能是空的"
        assert "dmr-eng-lost" in classes_of(h, "statusbar")
        assert h.text("chip-engine_link") == "读不到引擎账本"
        assert h.text("banner-detail-engine_missing") == "引擎账本文件不存在：/tmp/x.db"


# ------------------------------------------------------------------ 导航

async def test_engine_navigation_has_the_two_new_links_at_the_end_of_their_groups():
    async with running_console(engine_api()) as h:
        await login_engine(h)
        orders, tasks = h.element("nav-orders"), h.element("nav-tasks")
        assert (orders.text, orders.props["href"]) == ("订单成交", "/orders")
        assert (tasks.text, tasks.props["href"]) == ("多币种任务", "/tasks")
        # 「订单成交」在「交易」组的最后（风险中心之后）；「多币种任务」在「策略与行情」组的最后（选币名单之后）
        trading = [c for c in h.element("nav-risk").parent_slot.children if "dmr-nav" in c.classes]
        assert [c.id for c in trading][-2:] == [h.element("nav-risk").id, orders.id]
        strategy = [c for c in h.element("nav-watchlist").parent_slot.children if "dmr-nav" in c.classes]
        assert [c.id for c in strategy][-2:] == [h.element("nav-watchlist").id, tasks.id]
        assert not h.has("nav-dev")  # 替身开发链接在引擎模式下不显示（隐藏的元素用户模拟找不到）


async def test_default_mode_has_no_new_links_and_the_new_routes_only_say_engine_mode_only():
    api = EngineFakeKernelClient()  # 缺省模式的 /state（env = standin）；用这个替身是为了记下 post 有没有带 timeout_s
    api.set("state", make_state(seat=SEAT_MINE, allowed=allowed_all()))
    async with running_console(api) as h:
        await h.login()
        assert not h.has("nav-orders") and not h.has("nav-tasks")
        assert not h.has("chip-engine_mode") and h.has("chip-env")
        assert not h.has("engine-notice")
        for path, title in (("/tasks", "多币种任务"), ("/orders", "订单成交")):
            await h.goto(path, "engine-only")
            assert h.text("engine-only") == "这个页面只在引擎模式提供"
            assert h.text("page-header-title") == title
        assert api.calls_of("engine_symbols") == [] and api.calls_of("engine_fills") == []
        assert api.calls_of("orders") == []  # 订单成交页在缺省模式下不拉数据
        # 缺省模式的操作请求：post 不带 timeout_s（引擎模式才放宽到 8 秒）
        await h.goto("/", "btn-stop")
        await h.wait_until(lambda: h.enabled("btn-stop"), "停止可点")
        h.click("btn-stop")
        await h.wait_until(lambda: h.has("stop-confirm"), "停止弹窗")
        h.click("stop-confirm")
        await h.wait_until(lambda: api.posts_to("/ops/stop"), "发出停止请求")
        assert api.post_timeouts == [("/ops/stop", None)]


async def test_engine_mode_posts_ops_with_the_longer_timeout():
    api = engine_api()
    async with running_console(api) as h:
        await login_engine(h)
        await h.wait_until(lambda: h.enabled("btn-stop"), "停止可点")
        h.click("btn-stop")
        await h.wait_until(lambda: h.has("stop-confirm"), "停止弹窗")
        h.click("stop-confirm")
        await h.wait_until(lambda: api.posts_to("/ops/stop"), "发出停止请求")
        assert ("/ops/stop", 8.0) in api.post_timeouts


# ------------------------------------------------------------------ 运行中模式变了：整页重载

async def test_a_kernel_restarted_in_engine_mode_reloads_the_page_with_the_engine_layout():
    api = EngineFakeKernelClient()
    api.set("state", make_state(seat=SEAT_MINE, allowed=allowed_all()))
    async with running_console(api) as h:
        await h.login()
        assert h.has("chip-env") and not h.has("chip-engine_mode")
        api.set("health", ENGINE_HEALTH)
        api.set("state", make_engine_state(seat=SEAT_MINE, allowed=allowed_all()))
        h.advance(1)
        await h.wait_until(lambda: h.has("chip-engine_mode") and not h.has("chip-env"), "重载成引擎模式的外壳")
        await h.wait_until(lambda: h.has("nav-orders"), "导航多出订单成交")

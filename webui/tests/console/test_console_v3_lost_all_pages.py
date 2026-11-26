"""失联时 v3 每一页的全部按钮禁用（W3-fix 收进套件；原为独立安全审查的临时用例 G-safety/tools/test_gsafety_lost_all_pages.py）。

- 中英文下，11 个已登录页面在内核失联时，页面上每个 ui.button 都禁用；/dev 上直接调替身交易所、不经内核的 18 个替身工具除外
  （v2 发布版同样是这 18 个，安全审查已在 ui-v2-release-1 上核对）。
- 链路正常且持有席位时，总览五个操作与持仓页行内入口的启用情况与内核 ``allowed`` 表一致，中英文相同。

只新增用例；既有「失联全部按钮禁用」的断言仍在原测试文件里。席位与 allowed 的造数与 test_console_v3_tick_guard.seated_api 相同。
"""
from __future__ import annotations

import pytest
from nicegui import ui

from console_kit import lost
from test_console_v3_tick_guard import seated_api
from ui_kit import running_console

ROUTES = (("/", "btn-start"), ("/positions", "group-strategy"), ("/risk", "rk-kpis"), ("/strategy", "strategy-kpis"),
          ("/kline", "btn-kline-load"), ("/watchlist", "watchlist-status"), ("/trades", "btn-trades-query"),
          ("/stats", "btn-stats-query"), ("/oplog", "btn-load-more"), ("/settings", "btn-settings-refresh"), ("/dev", "dev-banner"))
OPS = ("start", "stop", "partial_close", "close_all", "switch")
V2_DEV_ENABLED_WHILE_LOST = frozenset({
    "dev-order-add", "dev-inject-trend-neutral", "dev-algo-take_profit", "dev-dir-SHORT", "dev-faults-reset", "dev-price-clear",
    "dev-inject-trend-bullish", "dev-order-reduce", "dev-inject-cross-down", "dev-inject-trend-missing", "dev-inject-cross-up",
    "dev-price-set", "dev-order-open", "dev-inject-trend-bearish", "dev-dir-LONG", "dev-algo-stop", "dev-faults-refresh",
    "dev-price-pct"})


def _buttons(h) -> list:
    return list(h.user.find(ui.button).elements)


@pytest.mark.parametrize("locale", ["zh-CN", "en-US"])
async def test_every_button_on_every_page_is_disabled_while_lost(locale):
    from dmr_console import prefs

    healthy = seated_api().script
    async with running_console(seated_api()) as h:
        await h.login()
        prefs.set_locale(h.browser_id(), locale)
        try:
            for path, marker in ROUTES:
                h.api.heal()
                for name in ("state", "positions", "positions_external"):
                    h.api.set(name, healthy[name])
                h.advance(60)
                await h.goto(path, marker)
                await h.wait_until(lambda: not h.has("banner-lost"), f"{path} 链路正常")
                await h.wait_until(lambda: any(b.enabled for b in _buttons(h)), f"{path} 链路正常时有可点的按钮")
                for name in ("trades", "stats", "candles", "watchlist"):
                    h.api.set(name, lost("timeout"))
                h.api.fail_all(lost("timeout"))
                h.advance(60)
                await h.wait_until(lambda: h.has("banner-lost"), f"{path} 失联横幅")

                # /dev：替身工具（标记 dev-*）直接调替身交易所、不经内核，v2 同样在失联时留着这 18 个可点（既有行为）；
                # 其余（外壳、席位、偏好、弹窗、页面刷新、经内核的开发页操作）都必须禁用。
                def offenders(path: str = path) -> list:
                    return [(b.text, sorted(b._markers)) for b in _buttons(h) if b.enabled
                            and not (path == "/dev" and any(m in V2_DEV_ENABLED_WHILE_LOST for m in b._markers))]
                await h.wait_until(lambda: not offenders(), f"{path} [{locale}] 全部按钮禁用", timeout_s=10)
        finally:
            prefs.set_locale(h.browser_id(), "zh-CN")  # 偏好在进程内存里：无论成败都还原，不影响后面的用例


@pytest.mark.parametrize("locale", ["zh-CN", "en-US"])
async def test_operation_entries_follow_allowed_and_seat_in_both_languages(locale):
    from dmr_console import prefs

    async with running_console(seated_api()) as h:
        await h.login()
        prefs.set_locale(h.browser_id(), locale)
        try:
            h.advance(60)
            await h.goto("/", "btn-start")
            await h.wait_until(lambda: h.enabled("btn-start"), "启动可点（allowed 且持有席位）")
            states = {k: h.enabled(f"btn-{k}") for k in OPS}
            assert states == {"start": True, "stop": False, "partial_close": True, "close_all": True, "switch": True}, states
            await h.goto("/positions", "group-strategy")
            await h.wait_until(lambda: h.has("btn-partial-1") and h.enabled("btn-partial-1"), "托管行的操作可点")
            assert h.enabled("btn-closeone-1")
            await h.wait_until(lambda: h.has("btn-ignore-2"), "待确认行")
            assert h.enabled("btn-ignore-2") and not h.enabled("btn-takeover-2")
        finally:
            prefs.set_locale(h.browser_id(), "zh-CN")

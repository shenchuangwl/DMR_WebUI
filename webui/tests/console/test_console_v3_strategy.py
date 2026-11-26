"""v3 W2-G4 策略页（只读）：页头与新鲜度、指标块、当前策略主卡、三张模型卡（状态、按模型绩效、关键参数）、运行控制提示、
名单概况、口径说明；数据只来自 /state、/stats（与统计页同一套拉取）、/config；错误原样显示；英文界面无汉字（内核原文除外）。

策略页替换了 W1-B 的骨架：骨架用例（test_console_v3_shell 的空态断言）对策略页不再适用，页头、导航高亮、页头在正文最前、
新鲜度与文档标题的断言原样搬到本文件（见 evidence/V3/W2-G4/test-changes.md）。
"""
from __future__ import annotations

import re

from console_kit import START_MS, FakeKernelClient, lost, make_stat_block, make_state
from dmr_console import labels as L
from dmr_console.client import KernelError
from ui_kit import running_console

CJK = re.compile(r"[　-〿㐀-䶿一-鿿＀-￯]")
RUN_CONTROL = "启动、停止与模型切换在总览的统一操作中执行"


def cfg(key: str, value, *, label: str, unit: str = "", group: str = "策略") -> dict:
    return {"key": key, "group": group, "label": label, "value": value, "default": value, "min": None, "max": None, "choices": [],
            "unit": unit, "apply": "立即生效", "affects_existing": False, "required_for_live": False, "requires_deploy_switch": False,
            "note": ""}


CONFIG = [
    cfg("trade_notional_usdt", "10", label="单笔名义金额", unit="USDT", group="资金"),
    cfg("leverage", 2, label="杠杆", unit="倍", group="资金"),
    cfg("margin_mode", "isolated", label="保证金模式", group="资金"),
    cfg("heartbeat_s", 30, label="心跳间隔", unit="秒", group="告警"),  # 与模型无关：不进任何模型卡
    cfg("takeover_symbols", [], label="接管清单", group="接管"),
    cfg("takeover_min_notional", "5", label="自动接管的名义金额下限", unit="USDT", group="接管"),
    cfg("m3_max_symbols", 0, label="模型 3 持仓上限", unit="个", group="模型3"),
    cfg("pending_remind_min", 30, label="待确认仓多久没处理就重复推送", unit="刻", group="接管"),  # 内核新单位：原样透传
]
STATS = {"overall": make_stat_block(count=17, wins=6, losses=11, net_pnl="-9.9268", win_rate="0.3529411764705882"),
         "groups": [{"key": "m1", "stats": make_stat_block(count=15, net_pnl="-11.5", win_rate="0.4")},
                    {"key": "op", "stats": make_stat_block(count=2, net_pnl="1.5734", win_rate="0")}],
         "mixed": make_stat_block(count=0)}


def strategy_api(**state_over) -> FakeKernelClient:
    api = FakeKernelClient()
    api.set("state", make_state(**state_over))
    api.set("stats", STATS)
    api.set("config", CONFIG)
    return api


async def open_strategy(h) -> None:
    await h.login()
    await h.goto("/strategy", "page-header")
    await h.wait_until(lambda: h.text("strategy-model-m1-count") != "—" and h.has("strategy-model-m1-param-leverage"), "统计与配置到齐")


def _children(element) -> list:
    return list(element.default_slot.children)


def _kernel(element) -> bool:
    return any("dmr-kernel-text" in node.classes or node.props.get("lang") == "zh-CN" for node in element.ancestors(include_self=True))


def _page_texts(h) -> list[str]:
    body = h.element("page-header").parent_slot.parent
    texts: list[str] = []
    for element in body.descendants(include_self=True):
        if _kernel(element):
            continue
        if isinstance(getattr(element, "text", None), str):
            texts.append(element.text)
        texts += [element.props[p] for p in ("label", "aria-label", "title", "placeholder") if isinstance(element.props.get(p), str)]
    return texts


def _calls(api: FakeKernelClient, name: str) -> int:
    return len(api.calls_of(name))


async def test_the_header_freshness_and_navigation_carry_over_from_the_skeleton():
    """骨架页用例里对策略页的页头断言（标题 h1、导航高亮、页头在正文最前、新鲜度、文档标题），换成真页面后照旧成立。"""
    async with running_console(strategy_api()) as h:
        await h.login()
        await h.goto("/strategy", "page-header")
        assert h.text("page-header-title") == "策略" and h.element("page-header-title").tag == "h1"
        assert "dmr-nav-active" in h.element("nav-strategy").classes and h.element("nav-strategy").props["aria-current"] == "page"
        assert _children(h.element("page-header").parent_slot.parent)[0] is h.element("page-header")  # 页头在正文最前
        await h.wait_until(lambda: h.has("page-header-updated") and h.text("page-header-updated").startswith(("更新于", "刚刚更新")), "新鲜度")
        assert h.user.client.title == "策略 · DMR 控制台"
        assert h.text("page-header-sub") == "生效模型、按模型绩效与策略配置（只读）" and h.text("btn-refresh") == "刷新"
        assert not h.has("strategy-empty")  # 骨架的「本页内容建设中」不再出现
        # 版式：页头 → 指标块 → 当前策略 → 三张模型卡 → 名单概况与口径说明
        order = [h.element(m).id for m in ("page-header", "strategy-kpis", "strategy-current", "strategy-models", "strategy-list",
                                           "strategy-notes")]
        body_ids = [e.id for e in h.element("page-header").parent_slot.parent.descendants()]
        assert [body_ids.index(i) for i in order] == sorted(body_ids.index(i) for i in order)


async def test_the_current_strategy_card_reads_the_state_like_the_status_strip():
    state = make_state()
    async with running_console(strategy_api()) as h:
        await open_strategy(h)
        assert h.text("strategy-current-name") == "模型 1 · 完全自动化量化交易" and h.text("strategy-current-status-text") == "生效中"
        assert h.text("strategy-current-desc").startswith("按选币名单自动开仓")
        gate = L.label_of(L.GATE_LABELS, state["model"]["gate"])
        assert h.text("strategy-current-gate") == gate and h.text("strategy-current-gate-sub") == "托管中 0 个"
        assert h.text("strategy-current-run-mode") == h.text("chip-run_mode") == "正常"  # 与状态条同名状态卡一致
        assert h.text("strategy-current-suppressions") == h.text("chip-suppressions") == "无"
        assert h.text("strategy-current-op-locks") == h.text("chip-op_locks") == "无"
        assert h.text("strategy-current-version") == str(state["model"]["version"])
        # 运行控制提示：文字照简报，附总览链接；页面上没有任何启动、停止、切换按钮
        assert h.text("strategy-run-control-text") == RUN_CONTROL and h.element("strategy-overview-link").props["href"] == "/"
        body = h.element("page-header").parent_slot.parent
        from nicegui import ui
        assert [b.text for b in body.descendants() if isinstance(b, ui.button)] == ["刷新"]


async def test_three_model_cards_show_status_performance_and_key_parameters():
    async with running_console(strategy_api()) as h:
        await open_strategy(h)
        status = {k: (h.text(f"strategy-model-{k}-status-text"), h.text(f"strategy-model-{k}-title")) for k in ("m1", "m2", "m3")}
        assert status == {"m1": ("生效中", "模型 1"), "m2": ("未生效", "模型 2"), "m3": ("预留", "模型 3")}
        assert "dmr-badge--brand" in h.element("strategy-model-m1-status").classes
        assert "dmr-badge--unknown" in h.element("strategy-model-m3-status").classes
        # 按模型绩效：统计页同一写法；没有分组的模型 0 笔；手动成交不进模型卡
        assert [h.text(f"strategy-model-m1-{k}") for k in ("count", "net", "winrate")] == ["15", "-11.50", "40.00%"]
        assert "dmr-val--down" in h.element("strategy-model-m1-net").classes
        assert [h.text(f"strategy-model-m2-{k}") for k in ("count", "net", "winrate")] == ["0", "—", "—"]
        assert h.text("strategy-model-m2-perf-note") == "还没有这个模型的成交"
        # 指标块：全部合计（含手动）
        assert [h.text(f"strategy-kpi-{k}-value") for k in ("count", "net", "winrate")] == ["17", "-9.93", "35.29%"]
        assert h.text("strategy-kpi-count-sub") == "盈 6 · 亏 11" and h.text("strategy-scope") == "统计范围：全部成交"
        # 关键参数：只读，按内核先后；中文界面名称照用内核原文（标 lang=zh-CN）
        assert h.text("strategy-model-m1-param-trade_notional_usdt") == "10 USDT" and h.text("strategy-model-m1-param-leverage") == "2 倍"
        assert h.text("strategy-model-m1-param-margin_mode") == "逐仓" and not h.has("strategy-model-m1-param-heartbeat_s")
        assert h.text("strategy-model-m2-param-takeover_min_notional") == "5 USDT"
        assert h.text("strategy-model-m3-param-m3_max_symbols") == "0 个"
        assert h.text("strategy-model-m2-param-pending_remind_min") == "30 刻"
        assert _kernel(h.element("strategy-model-m2-param-pending_remind_min"))  # 内核新单位「刻」原样透传，标为内核原文
        from nicegui import ui
        cards = h.element("strategy-models")
        assert not [e for e in cards.descendants() if isinstance(e, (ui.input, ui.select, ui.switch, ui.button))]  # 只读


async def test_the_universe_overview_and_the_methodology_notes():
    valid = {"known": True, "valid": True, "reason": "", "member_count": 30, "valid_until_ms": START_MS + 25 * 60_000}
    async with running_console(strategy_api(list=valid)) as h:
        await open_strategy(h)
        assert h.text("strategy-list-status-text") == "有效" and h.text("strategy-list-members") == "30"
        assert h.text("strategy-kpi-list-value") == "30" and h.text("strategy-kpi-list-sub").startswith("有效 · 剩余 ")
        assert not h.has("strategy-list-reason")  # 有效时没有原因（隐藏）
        assert all(h.has(f"strategy-note-{i}") for i in range(5)) and h.element("strategy-list-link").props["href"] == "/watchlist"
    async with running_console(strategy_api()) as h:  # 名单未接入：原因是内核原文
        await open_strategy(h)
        assert h.text("strategy-list-status-text") == "未接入" and h.text("strategy-list-reason") == "名单同步在 M4 接入"
        assert _kernel(h.element("strategy-list-reason"))


async def test_statistics_and_settings_are_fetched_slowly_and_at_once_on_refresh():
    api = strategy_api()
    async with running_console(api) as h:
        await open_strategy(h)
        stats, config = _calls(api, "stats"), _calls(api, "config")
        assert stats >= 1 and config == 1
        polled = _calls(api, "state")
        h.advance(10)  # 不到 30 秒：不再拉
        await h.wait_until(lambda: _calls(api, "state") > polled, "状态照常轮询")
        assert (_calls(api, "stats"), _calls(api, "config")) == (stats, config)
        h.advance(30)
        await h.wait_until(lambda: _calls(api, "stats") > stats and _calls(api, "config") > config, "30 秒后再拉")
        stats, config = _calls(api, "stats"), _calls(api, "config")
        h.click("btn-refresh")
        await h.wait_until(lambda: _calls(api, "stats") > stats and _calls(api, "config") > config, "刷新立即拉")
        # 本页不改统计页的时间范围（控制器里的 stats_query），只读它
        assert all(not {"since_ms", "until_ms"} & set(kwargs) for (name, _a, kwargs) in api.calls if name == "stats")


async def test_kernel_errors_are_shown_verbatim_in_the_section_error_line():
    api = strategy_api()
    api.set("stats", KernelError(503, "unavailable", "账本暂时读不到"))
    api.set("config", KernelError(503, "unavailable", "配置暂时读不到"))
    async with running_console(api) as h:
        await h.login()
        await h.goto("/strategy", "page-header")
        await h.wait_until(lambda: "账本暂时读不到" in h.text("strategy-errors") and "配置暂时读不到" in h.text("strategy-errors"), "错误原因")
        assert h.text("strategy-errors") == "统计：账本暂时读不到；配置：配置暂时读不到" and _kernel(h.element("strategy-errors"))
        assert h.text("strategy-model-m1-perf-note") == "统计：账本暂时读不到"
        assert h.text("strategy-model-m1-params-error") == "配置：配置暂时读不到"


async def test_the_refresh_button_is_disabled_while_the_kernel_is_lost():
    api = strategy_api()
    async with running_console(api) as h:
        await open_strategy(h)
        assert h.enabled("btn-refresh")
        api.fail_all(lost("timeout"))
        api.set("stats", lost("timeout"))
        h.advance(60)
        await h.wait_until(lambda: h.has("banner-lost") and not h.enabled("btn-refresh"), "失联时禁用")


async def test_the_page_in_english_has_no_chinese_outside_kernel_text():
    api = strategy_api(list={"known": True, "valid": False, "reason": "名单过期", "member_count": 3, "valid_until_ms": START_MS - 1})
    async with running_console(api) as h:
        await h.login()
        h.click("locale-en-US")
        await h.wait_until(lambda: h.has("nav-overview") and h.text("nav-overview") == "Overview", "英文")
        await h.goto("/strategy", "page-header")
        await h.wait_until(lambda: h.text("strategy-model-m1-count") != "—" and h.has("strategy-model-m1-param-leverage"), "英文页面搭好")
        assert h.text("page-header-title") == "Strategy" and h.user.client.title == "Strategy · DMR Console"
        assert h.text("strategy-current-title") == "Current strategy" and h.text("strategy-current-status-text") == "Active"
        assert h.text("strategy-run-control-text") == ("Start, stop and model switching are done in the unified operations on "
                                                       "the Overview page")
        assert h.text("strategy-model-m1-param-leverage") == "2x" and h.text("strategy-scope") == "Scope: All trades"
        leaks = [t for t in _page_texts(h) if CJK.search(t)]
        assert leaks == [], leaks
        assert h.text("strategy-list-reason") == "名单过期" and _kernel(h.element("strategy-list-reason"))

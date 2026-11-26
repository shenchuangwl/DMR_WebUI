"""v3 W2-G1：风险中心页 ``/risk``（只读）。

- 页头、新鲜度与导航（原骨架页用例里 /risk 的那一组，空态换成了正文）；
- 六个指标块的数取自 ``riskviews``；风控余量条的文字与语气取状态条的同名状态卡；交易限制与运行闸七项；
- 敞口分布：条形图与旁边的表格同一组数，多头用涨色、空头用跌色（随涨跌色习惯互换）；图有可访问名称；
- 持仓风险表的行就是 ``riskviews.position_risk_rows``；风险相关告警只列警告与严重；口径说明与 ``riskviews.method_notes`` 一致；
- 加载、空与错误三态（内核原因原样、标 lang=zh-CN）；只读：正文里没有任何按钮；
- 英文下正文没有汉字（内核原文除外）。

``leaks`` 等帮手也给总览页的测试用。
"""
from __future__ import annotations

import re

from console_kit import FakeKernelClient, lost, make_alert, make_position, make_state
from dmr_console import riskviews as R
from dmr_console.client import KernelError
from dmr_console.state import headroom_chips
from ui_kit import running_console

CJK = re.compile(r"[　-〿㐀-䶿一-鿿＀-￯]")
CJK_RUN = re.compile(r"[　-〿㐀-䶿一-鿿＀-￯]+")


# ------------------------------------------------------------------ 帮手（总览页测试共用）

def descendants(element):
    for slot in element.slots.values():
        for child in slot.children:
            yield child
            yield from descendants(child)


def _ancestors(element):
    while element is not None:
        yield element
        element = element.parent_slot.parent if element.parent_slot is not None else None


def shown(element) -> bool:
    return all(e.visible for e in _ancestors(element))


def kernel_marked(element) -> bool:
    return any(e.props.get("lang") == "zh-CN" or "dmr-kernel-text" in e.classes for e in _ancestors(element))


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from strings(item)


def kernel_texts(api: FakeKernelClient) -> list[str]:
    """替身脚本里内核给出的、含汉字的字符串（state、持仓、告警……）：英文界面里它们原样显示，不算泄漏。"""
    return [s for s in strings({k: v for k, v in api.script.items() if isinstance(v, (dict, list))}) if CJK.search(s)]


def body_of(h):
    """本页正文列（页头所在的列）。"""
    return h.element("page-header").parent_slot.parent


def leaks(root, kernel: list[str]) -> list[str]:
    """正文里看得见、又不是内核原文的汉字：元素文字、aria-label / title、表格表头与单元格、图表选项里的文字。"""
    from nicegui import ui

    out: list[str] = []
    for element in [root, *descendants(root)]:
        if not shown(element) or kernel_marked(element):
            continue
        texts = [element.text] if isinstance(getattr(element, "text", None), str) else []
        texts += [element.props[k] for k in ("aria-label", "title", "placeholder") if isinstance(element.props.get(k), str)]
        if isinstance(element, (ui.aggrid, ui.echart)):
            texts += list(strings(element.options))
        for text in texts:
            if any(not any(run in k for k in kernel) for run in CJK_RUN.findall(text)):
                out.append(f"{type(element).__name__}: {text!r}")
    return out


def buttons_in(root) -> list:
    from nicegui import ui

    return [e for e in descendants(root) if isinstance(e, ui.button)]


async def to_english(h) -> None:
    h.click("locale-en-US")
    await h.wait_until(lambda: h.has("nav-overview") and h.text("nav-overview") == "Overview", "整页按英文重建")


# ------------------------------------------------------------------ 数据

POSITIONS = [
    make_position(id=1, symbol="BTCUSDT", side="LONG", qty="0.010", mark_price="60000", liquidation_price="30000",
                  stop_price="58000", unrealized_pnl="12.50"),
    make_position(id=2, symbol="ETHUSDT", side="SHORT", qty="0.5", mark_price="3000", liquidation_price="3100",
                  stop_price="3050", unrealized_pnl="-40.00", protection_state="none"),
    make_position(id=3, symbol="SOLUSDT", side="LONG", status="pending", ownership="none", protection_state="none", qty="2",
                  mark_price="150", liquidation_price=None, stop_price=None, unrealized_pnl="-1.20",
                  pending_reason="不在接管清单"),
]
EXTERNAL = [make_position(id=4, symbol="DOGEUSDT", side="LONG", status="ignored", ownership="none", protection_state="none",
                          qty="1000", mark_price="0.1", liquidation_price=None, stop_price=None, unrealized_pnl="0.80")]
ALERTS = [make_alert(id=3, level="critical", kind="risk_tripped", message="风控触发：日亏损超限"),
          make_alert(id=2, level="info", kind="reconcile", message="对账一致"),
          make_alert(id=1, level="warning", kind="stream_gap", message="数据流中断 3 秒")]


def risk_state(**over):
    base = dict(account={"equity": "2000", "available": "1500", "wallet": "1980"},
                risk={"daily_loss_remaining": "8", "daily_loss_limit": "50"},
                limits={"used": 6, "reserved": 0, "cap": 30},
                counts={"managed": 2, "unprotected": 1, "pending": 1, "external": 1})
    base.update(over)
    return make_state(**base)


def risk_api(**state_over) -> FakeKernelClient:
    api = FakeKernelClient()
    api.set("state", risk_state(**state_over))
    api.set("positions", POSITIONS)
    api.set("positions_external", EXTERNAL)
    api.set("alerts", ALERTS)
    return api


async def open_risk(h, marker: str = "rk-risk-grid") -> None:
    await h.login()
    await h.goto("/risk", marker)


# ------------------------------------------------------------------ 页头与导航

async def test_the_risk_page_has_its_header_freshness_and_active_nav_item():
    async with running_console(risk_api()) as h:
        await open_risk(h, "page-header")
        assert h.text("page-header-title") == "风险中心" and h.element("page-header-title").tag == "h1"
        assert h.text("page-header-sub") == "敞口、杠杆、距强平与止损的距离、风控余量（只读）"
        assert "dmr-nav-active" in h.element("nav-risk").classes and h.element("nav-risk").props["aria-current"] == "page"
        assert list(body_of(h).default_slot.children)[0] is h.element("page-header")  # 页头在正文最前
        await h.wait_until(lambda: h.has("page-header-updated") and h.text("page-header-updated").startswith(("更新于", "刚刚更新")),
                           "新鲜度")
        assert h.user.client.title == "风险中心 · DMR 控制台"
        assert not h.has("risk-empty")  # 骨架页的「本页内容建设中」已换成正文


async def test_the_risk_page_is_read_only_and_keeps_its_data_when_the_kernel_is_lost():
    async with running_console(risk_api()) as h:
        await open_risk(h)
        assert buttons_in(body_of(h)) == []  # 正文里不放任何操作按钮
        h.api.fail_all(lost("timeout"))
        h.advance(60)
        await h.wait_until(lambda: h.has("banner-lost"), "失联横幅")
        await h.wait_until(lambda: "dmr-lost" in body_of(h).classes, "正文标失联")
        assert h.text("rk-kpi-equity-value") == "2,000.00" and h.has("rk-risk-grid")  # 失联前的数据留在屏上


# ------------------------------------------------------------------ 指标块

async def test_the_six_kpis_come_from_riskviews():
    async with running_console(risk_api()) as h:
        await open_risk(h)
        labels = [h.element(f"rk-kpi-{k}").default_slot.children[0].default_slot.children[-1].text
                  for k in ("equity", "used", "usage", "long", "short", "net")]
        assert labels == ["权益", "已用保证金", "资金利用率", "多头名义", "空头名义", "净敞口"]
        assert h.text("rk-kpi-equity-value") == "2,000.00" and h.text("rk-kpi-equity-sub") == "USDT · 钱包余额 1,980.00"
        assert h.text("rk-kpi-used-value") == "500.00" and h.text("rk-kpi-used-sub") == "USDT · 权益 − 可用保证金"
        assert h.text("rk-kpi-usage-value") == "25.00%" and h.text("rk-kpi-usage-sub") == "已用保证金 ÷ 权益"
        # 名义：BTC 0.01 × 60000 = 600，SOL 2 × 150 = 300，DOGE 1000 × 0.1 = 100（多头 1000）；ETH 0.5 × 3000 = 1500（空头）
        assert h.text("rk-kpi-long-value") == "1,000.00" and h.text("rk-kpi-short-value") == "1,500.00"
        assert h.text("rk-kpi-net-value") == "-500.00" and h.text("rk-kpi-net-sub") == "USDT · 总敞口 2,500.00"
        assert not h.has("rk-kpi-net-hint")  # 都算得出名义金额：没有「未计入」说明


async def test_positions_without_a_notional_are_counted_in_a_hint():
    api = risk_api()
    api.set("positions", [*POSITIONS, make_position(id=9, symbol="XRPUSDT", qty="5", mark_price=None, avg_price=None)])
    async with running_console(api) as h:
        await open_risk(h)
        await h.wait_until(lambda: h.has("rk-kpi-net-hint"), "未计入的说明")
        assert h.text("rk-kpi-net-hint") == "1 个持仓算不出名义金额，未计入"
        assert h.text("rk-panel-exposure-title") == "敞口分布"


# ------------------------------------------------------------------ 风控余量与交易限制

async def test_headroom_meters_reuse_the_status_bar_text_and_tone():
    async with running_console(risk_api()) as h:
        await open_risk(h)
        await h.wait_until(lambda: h.has("rk-headroom-margin_daily_loss"), "余量条")
        chips = {chip.key: chip for chip in headroom_chips(risk_state())}  # 状态条同名状态卡
        for key, chip in chips.items():
            assert h.text(f"rk-headroom-{key}-value") == chip.text, key
            assert f"dmr-meter--{chip.tone}" in h.element(f"rk-headroom-{key}").classes, key
        daily = h.element("rk-headroom-margin_daily_loss")
        assert h.text("rk-headroom-margin_daily_loss-value") == "余 8.00 USDT（限额 50.00）"
        assert "dmr-meter--warn" in daily.classes  # 余量 8 / 50 < 20%：与状态卡同为警示
        assert daily.props["role"] == "meter" and daily.props["aria-label"] == "日亏损余量"
        assert daily.props["aria-valuenow"] == "84" and daily.props["aria-valuetext"] == "余 8.00 USDT（限额 50.00）"
        assert h.text("rk-headroom-margin_daily_loss-meta") == "已用 84.00%"
        symbols = h.element("rk-headroom-margin_symbols")  # 名字含 e2e 保留词「合约」：不设角色与 aria-label
        assert "role" not in symbols.props and "aria-label" not in symbols.props
        assert h.text("rk-headroom-margin_symbols-value") == "余 24 个（已占 6 + 预占 0 / 上限 30）"
        assert h.text("rk-headroom-margin_trades-meta") == "内核未给出上限，不计算已用比例"
        assert "role" not in h.element("rk-headroom-margin_trades").props  # 没有上限：不画条，只读文字
        assert h.text("rk-headroom-risk-value") == "正常" and "dmr-meter--ok" in h.element("rk-headroom-risk").classes


async def test_the_gate_panel_lists_seven_status_items_with_their_tone():
    api = risk_api(model={"gate": "running", "suppressions": [{"code": "recovering", "label": "恢复中"}]})
    async with running_console(api) as h:
        await open_risk(h)
        keys = ("gate", "suppressions", "op_locks", "run_mode", "restrictions", "position_mode", "reconcile")
        await h.wait_until(lambda: h.has("rk-gate-gate"), "运行闸")
        assert [h.element(f"rk-gate-{key}").default_slot.children[0].default_slot.children[-1].text for key in keys] == [
            "开仓闸 · 托管", "抑制原因", "操作锁", "运行方式", "交易所限制", "持仓模式", "最近对账"]
        assert h.text("rk-gate-gate-value").startswith("运行中")
        assert "恢复中" in h.text("rk-gate-suppressions-value")
        assert h.text("rk-gate-run_mode-value") == "正常" and h.text("rk-gate-position_mode-value") == "双向持仓（对冲）"
        tones = {key: next(c for c in h.element(f"rk-gate-{key}").classes if c.startswith("dmr-sl__item--")) for key in keys}
        assert tones["suppressions"] in ("dmr-sl__item--warn", "dmr-sl__item--danger") and tones["op_locks"] == "dmr-sl__item--ok"


# ------------------------------------------------------------------ 敞口分布

async def test_the_exposure_chart_and_table_show_the_same_numbers():
    async with running_console(risk_api()) as h:
        await open_risk(h)
        await h.wait_until(lambda: h.has("rk-exposure-chart"), "敞口图")
        chart = h.element("rk-exposure-chart")
        assert chart.props["role"] == "img" and chart.props["aria-label"] == "多空敞口条形图（同样的数据见旁边的表格）"
        options = chart.options
        assert options["yAxis"]["data"] == ["ETHUSDT", "BTCUSDT", "SOLUSDT", "DOGEUSDT"]  # 总敞口从大到小
        long_, short = options["series"]
        assert (long_["name"], short["name"]) == ("多头", "空头")
        assert [d["value"] for d in long_["data"]] == [0.0, 600.0, 300.0, 100.0]
        assert [d["value"] for d in short["data"]] == [1500.0, 0.0, 0.0, 0.0]
        assert [d["label"]["formatter"] for d in short["data"]][0] == "1,500.00"
        assert long_["itemStyle"]["color"] != short["itemStyle"]["color"]
        heads = [h.text(f"rk-exposure-table-th-{k}") for k in ("symbol", "long", "short", "net", "gross")]
        assert heads == ["合约", "多头", "空头", "净敞口", "总敞口"]
        assert [e.text for e in h.elements("rk-exposure-table-symbol")] == ["ETHUSDT", "BTCUSDT", "SOLUSDT", "DOGEUSDT"]
        assert [e.text for e in h.elements("rk-exposure-table-net")] == ["-1,500.00", "+600.00", "+300.00", "+100.00"]
        assert [e.text for e in h.elements("rk-exposure-table-gross")] == ["1,500.00", "600.00", "300.00", "100.00"]


def test_the_exposure_colours_follow_the_up_down_habit_and_the_theme():
    from dmr_console.components.theme import updown_colors
    from dmr_console.pages import risk

    exp = R.exposure(POSITIONS)
    for updown in ("global", "cn"):
        for dark in (None, False, True):
            option = risk.exposure_option(exp, updown=updown, dark=dark)
            up, down = updown_colors(updown, dark)
            assert [s["itemStyle"]["color"] for s in option["series"]] == [up, down]  # 多头涨色、空头跌色
    assert risk.chart_look(None)[1] == "w-full dmr-chart-surface dmr-rk-chart"  # 跟随系统：与 K 线同样的白底板
    assert "dmr-chart-themed" in risk.chart_look(True)[1] and risk.chart_look(True)[0] is not None
    assert risk.chart_look(False)[0] is None and "dmr-chart-themed" in risk.chart_look(False)[1]
    assert risk.chart_height(exp) >= 168


# ------------------------------------------------------------------ 持仓风险表、告警、口径说明

async def test_the_position_risk_grid_rows_are_riskviews_rows_nearest_liquidation_first():
    async with running_console(risk_api()) as h:
        await open_risk(h)
        rows = h.rows("rk-risk-grid")
        expected = R.position_risk_rows(POSITIONS, EXTERNAL)
        assert [{k: v for k, v in r.items() if k != "row_class"} for r in rows] == expected
        assert [r["symbol"] for r in rows][:2] == ["ETHUSDT", "BTCUSDT"]  # ETH 距强平 3.33%，BTC 50%
        eth = rows[0]
        assert (eth["liq_distance"], eth["liq_tone"], eth["row_class"]) == ("3.33%", "danger", "dmr-row-danger")
        heads = [c["headerName"] for c in h.element("rk-risk-grid").options["columnDefs"]]
        assert heads == ["合约", "方向", "名义金额", "标记价", "强平价", "距强平", "止损价", "距止损", "未实现盈亏", "保护", "杠杆", "归属"]


async def test_risk_alerts_list_only_warnings_and_critical_ones():
    async with running_console(risk_api()) as h:
        await open_risk(h)
        await h.wait_until(lambda: len(h.rows("rk-alerts-grid")) == 2, "两条风险告警")
        assert [r["level"] for r in h.rows("rk-alerts-grid")] == ["严重", "警告"]
        message = next(c for c in h.element("rk-alerts-grid").options["columnDefs"] if c["field"] == "message")
        assert message["cellClass"] == "dmr-kernel-text" and message["tooltipField"] == "message"  # 告警内容是内核原文
        link = h.element("rk-alerts-link")
        assert link.text == "查看全部告警" and link.props["href"] == "/oplog?section=alerts"


async def test_with_no_risk_alerts_the_slot_says_so():
    api = risk_api()
    api.set("alerts", [make_alert(id=1, level="info", message="对账一致")])
    async with running_console(api) as h:
        await open_risk(h)
        await h.wait_until(lambda: h.has("rk-alerts-empty") and h.text("rk-alerts-empty") == "（暂无警告或严重告警）", "空提示")


async def test_the_method_notes_match_riskviews():
    from dmr_console.pages import risk

    async with running_console(risk_api()) as h:
        await open_risk(h)
        assert [(key, h.text(f"rk-method-{key}")) for key in risk.RISK_NOTES] == R.method_notes(*risk.RISK_NOTES)
        assert "仅提示" in h.text("rk-method-tone")


# ------------------------------------------------------------------ 加载、空、错误

async def test_no_positions_shows_an_empty_state_with_the_reason():
    api = risk_api()
    api.set("positions", [])
    api.set("positions_external", [])
    async with running_console(api) as h:
        await open_risk(h, "rk-exposure-empty")
        assert h.text("rk-exposure-empty-title") == "当前没有持仓"
        assert h.text("rk-exposure-empty-desc") == "登记持仓、待确认与外部持仓都为空，没有敞口。"
        assert h.text("rk-risk-empty-title") == "当前没有持仓" and not h.has("rk-risk-grid") and not h.has("rk-exposure-chart")
        assert h.text("rk-kpi-long-value") == "0.00" and h.text("rk-kpi-net-value") == "0.00"


async def test_a_kernel_refusal_for_positions_is_shown_verbatim_in_the_panels():
    api = risk_api()
    api.set("positions_external", KernelError(503, "unavailable", "外部持仓快照暂时读不到"))
    async with running_console(api) as h:
        await open_risk(h, "rk-exposure-empty")
        assert h.text("rk-exposure-empty-title") == "持仓暂时读不到"
        desc = h.element("rk-exposure-empty-desc")
        assert desc.text == "外部持仓快照暂时读不到" and desc.props["lang"] == "zh-CN"  # 内核原因原样
        assert h.text("rk-kpi-long-value") == "—" and not h.has("rk-risk-grid")
        api.heal()
        api.set("positions_external", EXTERNAL)
        h.advance(60)
        await h.wait_until(lambda: h.has("rk-risk-grid"), "恢复后出表")
        assert not h.has("rk-exposure-empty")


# ------------------------------------------------------------------ 英文

async def test_in_english_the_risk_page_has_no_chinese_outside_kernel_text():
    api = risk_api()
    async with running_console(api) as h:
        await h.login()
        await to_english(h)
        await h.goto("/risk", "rk-risk-grid")
        await h.wait_until(lambda: len(h.rows("rk-alerts-grid")) == 2 and h.has("rk-exposure-chart"), "数据到齐")
        assert h.text("page-header-title") == "Risk" and h.user.client.title == "Risk · DMR Console"
        assert h.text("rk-panel-headroom-title") == "Risk headroom" and h.text("rk-panel-method-title") == "Methodology"
        assert h.text("rk-kpi-net-sub") == "USDT · gross 2,500.00"
        assert leaks(body_of(h), kernel_texts(api)) == []

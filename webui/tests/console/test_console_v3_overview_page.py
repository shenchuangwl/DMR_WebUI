"""v3 W2-G1：总览页（工作台）的新版式。既有安全与语义断言（失联全部按钮禁用、置灰规则、操作流程、重新恢复）仍由
test_console_pages_overview.py、test_console_pages_ops.py 等原文件断言；这里只断言新增的部分：

- 页头（标题、副标题、新鲜度、既有「刷新」放在页头右侧）；六个指标块的数取自 ``riskviews`` 与 /state；
- 「统一操作」面板里五个按钮、含义、原因与「重新恢复」都在，内核给的含义与原因标 lang=zh-CN；
- 「风控余量」（文字与语气同状态条，附「查看风险中心」）、「持仓快照」（按 |未实现盈亏| 取前 5 个，附「查看全部持仓」）；
- 「状态与可执行操作」「最近告警」放进面板；「口径说明」与 ``riskviews.method_notes`` 一致；
- 英文下正文没有汉字（内核原文除外）。
"""
from __future__ import annotations

from console_kit import make_position, make_state
from dmr_console import riskviews as R
from dmr_console.client import KernelError
from dmr_console.state import SEAT_REASON, headroom_chips
from test_console_v3_risk_page import (CJK_RUN, EXTERNAL, POSITIONS, body_of, kernel_marked, kernel_texts, leaks, risk_api, risk_state,
                                       shown, descendants, to_english)
from ui_kit import running_console

OPS = ("start", "stop", "partial_close", "close_all", "switch")


def _children(element) -> list:
    return list(element.default_slot.children)


def _inside(element, marker: str) -> bool:
    node = element
    while node is not None:
        if marker in node._markers:
            return True
        node = node.parent_slot.parent if node.parent_slot is not None else None
    return False


def kpi_label(h, marker: str) -> str:
    return _children(_children(h.element(marker))[0])[-1].text


async def open_overview(h) -> None:
    await h.login()
    await h.wait_until(lambda: h.has("ov-snapshot-table") or h.has("ov-snapshot-empty"), "持仓快照到齐")


# ------------------------------------------------------------------ 页头与指标块

async def test_the_overview_header_has_title_subtitle_freshness_and_the_refresh_button():
    async with running_console(risk_api()) as h:
        await open_overview(h)
        assert h.text("page-header-title") == "总览" and h.element("page-header-title").tag == "h1"
        assert h.text("page-header-sub") == "账户、风控余量、持仓与统一操作一览"
        assert _children(body_of(h))[0] is h.element("page-header")
        refresh = h.element("btn-refresh")
        assert refresh.text == "刷新" and "dmr-page-head__actions" in refresh.parent_slot.parent.classes  # 既有按钮放到页头右侧
        await h.wait_until(lambda: h.has("page-header-updated") and h.text("page-header-updated").startswith(("更新于", "刚刚更新")),
                           "新鲜度")
        assert h.user.client.title == "总览 · DMR 控制台"


async def test_the_six_kpis_come_from_riskviews_and_the_state_counts():
    async with running_console(risk_api()) as h:
        await open_overview(h)
        markers = ("equity", "available", "usage", "pnl", "positions", "daily")
        assert [kpi_label(h, f"ov-kpi-{k}") for k in markers] == ["权益", "可用保证金", "资金利用率", "未实现盈亏合计", "持仓", "日亏损余量"]
        assert h.text("ov-kpi-equity-value") == "2,000.00" and h.text("ov-kpi-equity-sub") == "USDT · 钱包余额 1,980.00"
        assert h.text("ov-kpi-available-value") == "1,500.00" and h.text("ov-kpi-available-sub") == "USDT · 已用 500.00"
        assert h.text("ov-kpi-usage-value") == "25.00%"
        # 未实现盈亏合计 = 12.50 − 40.00 − 1.20 + 0.80（登记持仓、待确认与外部持仓）
        await h.wait_until(lambda: h.text("ov-kpi-pnl-value") == "-27.90", "未实现盈亏合计")
        assert "dmr-val--down" in h.element("ov-kpi-pnl-value").classes and h.text("ov-kpi-pnl-sub") == "USDT · 4 个持仓"
        assert h.text("ov-kpi-positions-value") == "托管 2" and h.text("ov-kpi-positions-sub") == "无保护 1 · 外部 1 · 待确认 1"
        assert "dmr-kpi--danger" in h.element("ov-kpi-positions").classes  # 有无保护持仓：与状态条同为危险
        assert h.text("ov-kpi-daily-value") == "8.00" and h.text("ov-kpi-daily-sub") == "USDT · 限额 50.00"
        assert "dmr-kpi--warn" in h.element("ov-kpi-daily").classes  # 语气取余量条（状态卡）：8 / 50 < 20% 为警示


async def test_the_counts_tile_is_neutral_without_unprotected_or_pending_positions():
    api = risk_api(counts={"managed": 3, "unprotected": 0, "pending": 0, "external": 0})
    async with running_console(api) as h:
        await open_overview(h)
        assert h.text("ov-kpi-positions-value") == "托管 3" and "dmr-kpi--neutral" in h.element("ov-kpi-positions").classes
        assert "dmr-val--neutral" in h.element("ov-kpi-positions-value").classes


# ------------------------------------------------------------------ 统一操作

async def test_the_operations_panel_keeps_every_button_meaning_reason_and_recover():
    async with running_console(risk_api()) as h:
        await open_overview(h)
        assert h.text("ov-panel-ops-title") == "统一操作"
        for key in OPS:
            for marker in (f"btn-{key}", f"meaning-{key}"):
                assert _inside(h.element(marker), "ov-panel-ops"), marker
        assert [h.element(f"btn-{key}").text for key in OPS] == ["启动", "停止", "部分平仓", "一键全部平仓", "切换模型"]
        recover = h.element("recover-message")  # 「重新恢复」与它的结果行在面板标题栏右侧（按钮平时隐藏）
        assert _inside(recover, "ov-panel-ops") and "dmr-panel__actions" in recover.parent_slot.parent.classes
        # 内核给的含义与原因原样显示，标 lang=zh-CN；控制台自己的文字不标
        assert h.text("meaning-start") == "打开开仓闸，按信号自动开仓" and h.element("meaning-start").props.get("lang") == "zh-CN"
        assert h.text("meaning-switch") == "切换生效模型：先预览，再确认" and "lang" not in h.element("meaning-switch").props
        assert h.text("reason-stop") == "开仓闸已关闭" and h.element("reason-stop").props.get("lang") == "zh-CN"
        assert h.text("reason-start") == SEAT_REASON and "lang" not in h.element("reason-start").props


async def test_the_recover_button_sits_in_the_operations_panel_while_recovering():
    api = risk_api(model={"suppressions": [{"code": "recovering", "label": "恢复中"}]})
    async with running_console(api) as h:
        await open_overview(h)
        await h.wait_until(lambda: h.has("btn-recover"), "出现重新恢复按钮")
        button = h.element("btn-recover")
        assert button.text == "重新恢复" and _inside(button, "ov-panel-ops") and "dmr-btn-warn" in button.classes


# ------------------------------------------------------------------ 风控余量与持仓快照

async def test_the_headroom_panel_reuses_the_status_bar_items_and_links_to_the_risk_page():
    async with running_console(risk_api()) as h:
        await open_overview(h)
        for chip in headroom_chips(risk_state()):
            assert h.text(f"ov-headroom-{chip.key}-value") == chip.text, chip.key
            assert f"dmr-meter--{chip.tone}" in h.element(f"ov-headroom-{chip.key}").classes, chip.key
        link = h.element("ov-risk-link")
        assert link.text == "查看风险中心" and link.props["href"] == "/risk" and _inside(link, "ov-panel-headroom")


async def test_the_position_snapshot_lists_the_top_five_by_absolute_unrealized_pnl():
    api = risk_api()
    extra = [make_position(id=10 + i, symbol=f"X{i}USDT", unrealized_pnl=str(i)) for i in range(3)]  # |PnL| 0、1、2
    api.set("positions", [*POSITIONS, *extra])
    async with running_console(api) as h:
        await open_overview(h)
        await h.wait_until(lambda: len(h.elements("ov-snapshot-table-row")) == 5, "前 5 个")
        expected, total = R.pnl_leaders([*POSITIONS, *extra], EXTERNAL)
        cells = h.elements("ov-snapshot-table-symbol")
        assert [_children(c)[0].text for c in cells] == [r["symbol"] for r in expected] == ["ETHUSDT", "BTCUSDT", "X2USDT", "SOLUSDT",
                                                                                            "X1USDT"]
        assert [_children(c)[1].text for c in cells][:2] == ["托管中", "托管中"]
        pnl = [_children(c)[0] for c in h.elements("ov-snapshot-table-pnl")]
        assert [p.text for p in pnl][:2] == ["-40.00", "+12.50"]
        assert "dmr-neg" in pnl[0].classes and "dmr-pos" in pnl[1].classes
        sides = [_children(c)[0] for c in h.elements("ov-snapshot-table-side")]
        assert [s.text for s in sides][:2] == ["空 SHORT", "多 LONG"] and "dmr-side--short" in sides[0].classes
        badges = [_children(c)[0] for c in h.elements("ov-snapshot-table-protection")]
        assert "dmr-badge--danger" in badges[0].classes and "dmr-badge--ok" in badges[1].classes  # ETH 托管中无保护
        assert h.text("ov-positions-count") == f"共 {total} 个持仓" == "共 7 个持仓"
        link = h.element("ov-positions-link")
        assert link.text == "查看全部持仓" and link.props["href"] == "/positions"
        heads = [h.text(f"ov-snapshot-table-th-{k}") for k in ("symbol", "side", "pnl", "protection")]
        assert heads == ["合约", "方向", "未实现盈亏", "保护"]


async def test_the_position_snapshot_explains_why_it_is_unavailable_or_empty():
    api = risk_api()
    api.set("positions", KernelError(503, "unavailable", "持仓快照暂时读不到"))  # 从没拉到过：显示内核原因
    api.set("positions_external", [])
    async with running_console(api) as h:
        await h.login()
        await h.wait_until(lambda: h.has("ov-snapshot-empty") and h.text("ov-snapshot-empty-title") == "持仓暂时读不到", "错误")
        assert h.text("ov-snapshot-empty-desc") == "持仓快照暂时读不到" and h.element("ov-snapshot-empty-desc").props["lang"] == "zh-CN"
        assert h.text("ov-kpi-pnl-value") == "—" and not h.has("ov-snapshot-table")
        api.set("positions", [])
        h.advance(60)
        await h.wait_until(lambda: h.text("ov-snapshot-empty-title") == "当前没有持仓", "拉到了：空态说明原因")
        assert h.text("ov-snapshot-empty-desc") == "登记持仓、待确认与外部持仓都为空。"
        assert "lang" not in h.element("ov-snapshot-empty-desc").props and not h.has("ov-positions-count")
        assert h.text("ov-kpi-pnl-value") == "—"  # 一个持仓都没有：合计无从谈起


# ------------------------------------------------------------------ 表格进面板、口径说明

async def test_the_allowed_table_and_recent_alerts_sit_in_panels():
    async with running_console(risk_api()) as h:
        await open_overview(h)
        table = h.element("allowed-table")
        assert _inside(table, "ov-panel-allowed") and h.text("ov-panel-allowed-title") == "状态与可执行操作"
        assert [c["label"] for c in table.props["columns"]] == ["操作", "当前", "原因 / 说明"]
        assert table.props["columns"][2]["classes"] == "dmr-kernel-text"  # 原因一列是内核原文
        await h.wait_until(lambda: h.has("alerts-grid"), "告警表")
        assert _inside(h.element("alerts-grid"), "ov-panel-alerts") and h.text("ov-panel-alerts-title") == "最近告警"
        assert [r["level"] for r in h.rows("alerts-grid")] == ["严重", "提示", "警告"]  # 最近告警不过滤级别（与原来相同）
        columns = h.element("alerts-grid").options["columnDefs"]
        assert [c["field"] for c in columns] == ["time", "level", "kind", "message", "delivered"]  # 列与顺序不变
        assert next(c for c in columns if c["field"] == "message")["cellClass"] == "dmr-kernel-text"  # 告警内容是内核原文


async def test_the_method_notes_match_riskviews():
    from dmr_console.pages import overview

    async with running_console(risk_api()) as h:
        await open_overview(h)
        assert [(k, h.text(f"ov-method-{k}")) for k in overview.OVERVIEW_NOTES] == R.method_notes(*overview.OVERVIEW_NOTES)


# ------------------------------------------------------------------ 英文

def table_leaks(root, kernel: list[str]) -> list[str]:
    """``ui.table`` 的表头与单元格（内核原文列除外）。"""
    from nicegui import ui

    out = []
    for element in [root, *descendants(root)]:
        if not isinstance(element, ui.table) or not shown(element) or kernel_marked(element):
            continue
        columns = element.props.get("columns", [])
        texts = [str(c.get("label", "")) for c in columns]
        texts += [str(row.get(c["field"], "")) for row in element.props.get("rows", []) for c in columns
                  if "dmr-kernel-text" not in str(c.get("classes", ""))]
        out += [t for t in texts if any(not any(run in k for k in kernel) for run in CJK_RUN.findall(t))]
    return out


async def test_in_english_the_overview_has_no_chinese_outside_kernel_text():
    api = risk_api()
    async with running_console(api) as h:
        await h.login()
        await to_english(h)
        await h.wait_until(lambda: h.has("ov-snapshot-table") and h.has("alerts-grid"), "数据到齐")
        assert h.text("page-header-title") == "Overview" and h.text("btn-refresh") == "Refresh"
        assert h.text("ov-kpi-positions-value") == "2 managed"
        assert h.text("ov-kpi-positions-sub") == "1 unprotected · 1 external · 1 pending"
        assert h.text("ov-positions-count") == "4 positions in total"
        assert [h.element(f"btn-{key}").text for key in OPS] == ["Start", "Stop", "Partial close", "Close all positions", "Switch model"]
        kernel = kernel_texts(api)
        assert leaks(body_of(h), kernel) == []
        assert table_leaks(body_of(h), kernel) == []

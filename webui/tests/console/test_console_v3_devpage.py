"""v3 W2-G5：替身开发页的页头、替身横幅、指标块、面板重排与英文界面。

请求、参数、按钮与日志行由 ``test_console_pages_ops.py`` 的开发页用例覆盖（中文逐字不变）。
"""
from __future__ import annotations

from test_console_pages_ops import api_with, make_dev
from test_console_v3_dialogs import click, han, page_texts
from ui_kit import running_console

TITLES = {
    "dev-panel-test-open": "测试造仓（走内核 /dev/test_open，需要操作席位）",
    "dev-panel-inject": "信号注入（走内核 /dev/inject_signal，需要操作席位）",
    "dev-panel-manual": "模拟手动下单（直接调替身交易所，绕过内核）",
    "dev-panel-faults": "故障开关（替身 /dev/faults）",
    "dev-panel-price": "价格覆盖（替身 /dev/price_override）",
    "dev-panel-log": "最近的开发操作",
}


async def test_panels_keep_the_v2_card_titles_and_the_banner_stays_first(tmp_path):
    seen: list = []
    async with running_console(api_with(), dev=make_dev(tmp_path, seen)) as h:
        await h.login()
        await h.goto("/dev", "dev-banner")
        await h.wait_until(lambda: h.has("dev-content"), "工具区")
        assert h.text("page-header-title") == "替身开发"
        sub = h.text("page-header-sub")  # 端到端测试按卡片标题里的这些文字唯一定位所在卡片：页头说明里不能再出现
        assert sub and not any(s in sub for s in ("模拟手动下单", "测试造仓（走内核", "信号注入（走内核"))
        body = h.element("dev-banner").parent_slot.parent
        children = [c for c in body.default_slot.children if c._markers]
        assert children[0]._markers[0] == "page-header" and children[1]._markers == ["dev-banner"]
        assert h.text("dev-banner") == "替身环境 · 非真实交易" and "dmr-standin-tag" in h.element("dev-banner").classes
        panels = [c for c in h.element("dev-content").default_slot.children]
        assert [p._markers[0] for p in panels] == list(TITLES)
        for marker, title in TITLES.items():
            assert h.text(f"{marker}-title") == title and h.element(marker).tag == "section"
        manual = h.element("dev-panel-manual")
        assert "dmr-card-bypass" in manual.classes and "dmr-panel--warn" in manual.classes
        # 每个面板里的元素仍在原来的面板里（端到端测试按标题找到所在面板，再找「合约」「数量」与按钮）
        inside = {e.id for e in manual.descendants()}
        for marker in ("dev-m-symbol", "dev-m-qty", "dev-m-trigger", "dev-dir-label", "dev-order-open", "dev-algo-stop"):
            assert h.element(marker).id in inside
        assert [h.element(m).props["label"] for m in ("dev-symbol", "dev-notional")] == ["合约", "名义金额（USDT）"]
        assert h.text("dev-test-open-LONG") == "测试造仓 · 多 LONG" and h.text("dev-algo-take_profit") == "挂止盈"
        assert "dmr-kernel-text" in h.element("dev-log").classes


async def test_kpis_count_open_fault_switches_and_page_actions(tmp_path):
    seen: list = []
    async with running_console(api_with(), dev=make_dev(tmp_path, seen)) as h:
        await h.login()
        await h.goto("/dev", "dev-banner")
        await h.wait_until(lambda: h.has("dev-content") and h.text("dev-kpi-faults-value") == "1", "读到一个打开的故障开关")
        assert "dmr-kpi--warn" in h.element("dev-kpi-faults").classes
        assert h.text("dev-kpi-faults-sub") == "共 7 个"
        await h.wait_until(lambda: h.text("dev-kpi-ops-value") != "0", "读取开关记为一次操作")
        before = int(h.text("dev-kpi-ops-value"))
        h.click("dev-price-clear")
        await h.wait_until(lambda: int(h.text("dev-kpi-ops-value")) == before + 1, "本页操作 +1")
        assert h.text("dev-log").startswith("清除价格覆盖 BTCUSDT 成功")


async def test_outside_the_standin_the_kpis_are_hidden_too(tmp_path):
    from console_kit import make_state

    seen: list = []
    async with running_console(api_with(state=make_state(env="testnet")), dev=make_dev(tmp_path, seen)) as h:
        await h.login()
        await h.goto("/dev", "dev-unavailable")
        assert not h.has("dev-kpis") and not h.has("dev-content")


async def test_the_dev_page_in_english_shows_no_chinese_outside_kernel_text(tmp_path):
    seen: list = []
    async with running_console(api_with(), dev=make_dev(tmp_path, seen)) as h:
        await h.login()
        h.click("locale-en-US")
        await h.wait_until(lambda: h.has("nav-overview") and h.text("nav-overview") == "Overview", "英文")
        await h.goto("/dev", "dev-banner")
        await h.wait_until(lambda: h.has("dev-content") and h.text("dev-kpi-faults-value") == "1", "工具区")
        click(h, "dev-dir-SHORT")
        await h.wait_until(lambda: h.text("dev-dir-label") == "Position side: Short", "方向")
        texts = page_texts(h.element("dev-content")) + page_texts(h.element("dev-kpis")) + page_texts(h.element("page-header"))
        assert han(texts) == [], han(texts)
        assert h.text("dev-banner") == "Stand-in · Not real trading"
        assert h.text("dev-panel-manual-title") == "Simulated manual orders (straight to the stand-in exchange, bypassing the kernel)"
        assert h.text("dev-algo-stop") == "Place Stop-loss" and h.text("dev-test-open-LONG") == "Test position · Long"
        assert "Read fault switches succeeded" in h.text("dev-log").splitlines()

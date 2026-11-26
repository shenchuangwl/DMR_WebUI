"""内核原文的语言标注（W3-fix，G5 N9，WCAG 3.1.2）：凡是带 ``dmr-kernel-text`` 的 NiceGUI 元素同时管 ``lang``。

- 文字元素：显示的文字里有汉字（内核原文）时 ``lang=zh-CN``；只有控制台自己的英文、数字或为空时不带 lang（随页面语言，
  不把英文误标成中文）。容器元素固定 ``lang=zh-CN``。
- 表格单元格（AG Grid 的 cellClass、q-table 列的 classes）只能加类名、设不了属性，不在本用例范围（见 W3-fix 报告）。

只新增用例。
"""
from __future__ import annotations

import asyncio
import re

import pytest
from nicegui import ui
from nicegui.elements.mixins.text_element import TextElement

from console_kit import FakeKernelClient, make_position, make_state
from dmr_console.client import KernelError
from ui_kit import running_console

HAN = re.compile(r"[　-〿㐀-䶿一-鿿＀-￯]")
ROUTES = (("/", "btn-start"), ("/positions", "group-strategy"), ("/risk", "rk-kpis"), ("/strategy", "strategy-kpis"),
          ("/kline", "btn-kline-load"), ("/watchlist", "watchlist-status"), ("/trades", "btn-trades-query"),
          ("/stats", "btn-stats-query"), ("/oplog", "btn-load-more"), ("/settings", "btn-settings-refresh"), ("/dev", "dev-banner"))


def test_kernel_lang_follows_the_han_characters_in_the_text():
    from dmr_console.components import kit

    assert kit.kernel_lang("开仓闸已关闭") == "zh-CN" and kit.kernel_lang("State: 状态暂时读不到") == "zh-CN"
    assert kit.kernel_lang("（暂无）") == "zh-CN"  # 全角标点也算
    for text in ("Partial close submitted: closed", "", "BTCUSDT · 15m", None, 3):
        assert kit.kernel_lang(text) is None, text


async def test_kernel_text_keeps_the_lang_of_a_text_element_in_step_with_its_text():
    from dmr_console.components import kit

    async with running_console() as h:
        await h.login()
        with h.element("statusbar"):
            label = kit.kernel_text(ui.label("模型 2 不是生效模型"))
            box = kit.kernel_text(ui.element("div"))
        assert "dmr-kernel-text" in label.classes and label.props["lang"] == "zh-CN"
        label.set_text("Close submitted: closed")  # 同一元素改显示控制台自己的英文
        assert "lang" not in label.props and label.text == "Close submitted: closed"
        label.set_text("")
        assert "lang" not in label.props
        label.set_text("已停止，无需再停止")
        assert label.props["lang"] == "zh-CN"
        assert "dmr-kernel-text" in box.classes and box.props["lang"] == "zh-CN"  # 容器固定标注


def _api() -> FakeKernelClient:
    api = FakeKernelClient()
    api.set("state", make_state(counts={"managed": 1, "pending": 1}))
    api.set("positions", [make_position(symbol="哈基米USDT")])
    # 各页的分区错误行显示内核原文（混着当前语言的分区名）
    for name, reason in (("trades", "逐笔记录暂时读不到"), ("stats", "统计暂时读不到"), ("watchlist", "选币名单暂时读不到"),
                         ("candles", "K 线暂时读不到"), ("orders", "挂单快照暂时读不到"), ("config", "配置暂时读不到")):
        api.set(name, KernelError(503, "unavailable", reason))
    return api


@pytest.mark.parametrize("locale", ["en-US", "zh-CN"])
async def test_every_kernel_text_element_on_every_page_carries_the_language_of_what_it_shows(locale):
    from dmr_console import prefs

    checked_han = 0
    async with running_console(_api()) as h:
        await h.login()
        prefs.set_locale(h.browser_id(), locale)
        for path, marker in ROUTES:
            await h.goto(path, marker)
            h.advance(60)
            await h.wait_until(lambda: h.has("chip-gate"), f"{path} 搭好")
            await asyncio.sleep(0.4)  # 等本页自己的拉取与几个刷新周期：分区错误行写进内核原文
            for element in list(h.user.client.elements.values()):
                if "dmr-kernel-text" not in element.classes:
                    continue
                if isinstance(element, TextElement):
                    text = element.text or ""
                    where = (path, locale, text[:40], sorted(element._markers))
                    if HAN.search(text):
                        checked_han += 1
                        assert element.props.get("lang") == "zh-CN", where
                    elif "_text_to_model_text" in vars(element):  # kit.kernel_text 管的元素：英文、空文字不带 lang
                        assert "lang" not in element.props, where
                    # 其余是按来源切换的既有写法（策略页 _kernel、K 线 _kv）：内核原文那一侧固定标 zh-CN，空着时也标，无害
                else:
                    assert element.props.get("lang") == "zh-CN", (path, locale, element.tag, sorted(element._markers))
        prefs.set_locale(h.browser_id(), "zh-CN")
    assert checked_han >= 5, checked_han  # 确实查到了显示内核原文的元素（各页分区错误行等）

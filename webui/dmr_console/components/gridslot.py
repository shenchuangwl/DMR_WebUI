"""「有数据才出现」的表格位。

数据还没到：只显示「加载中…」（旁边一个转圈，P-93）；到了但是空：显示空提示（不画一张只有表头的空表）；有行：整体重建一张 AG Grid。
重建而不是显示/隐藏：AG Grid 在隐藏的容器里初始化会量不到宽度，而它本来每次更新也是整体重建的。
"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from typing import Any

from nicegui import ui

from dmr_console.i18n import N_, tr


class GridSlot:
    def __init__(self, grid_marker: str, empty_marker: str, make_options: Callable[[list[dict[str, Any]]], dict[str, Any]], *,
                 empty_text: str = N_("（无）")) -> None:
        self._grid_marker = grid_marker
        self._empty_marker = empty_marker
        self._make_options = make_options
        self._empty_text = empty_text
        self._holder = ui.column().classes("w-full gap-1")
        self.show([], loaded=False)

    def show(self, rows: list[dict[str, Any]], *, loaded: bool) -> None:
        self._holder.clear()
        with self._holder:
            if rows:
                ui.aggrid(self._make_options(rows), auto_size_columns=False).mark(self._grid_marker)
            else:
                # 加载中与真的为空是两种状态：按已有参数 loaded 切类名，文字不变。加载中另有一个转圈（P-93）：与文字同在
                # 一个外观容器里、排在文字之后、对读屏隐藏（aria-hidden），文字「加载中…」仍是这个状态的说明
                with nullcontext() if loaded else ui.element("div").classes("dmr-loading-slot"):
                    # 空提示与「加载中…」按当前语言（页面传进来的空提示可以是源文，也可以是已翻译的文字）
                    ui.label(tr(self._empty_text) if loaded else tr("加载中…")).classes(
                        "dmr-empty" if loaded else "dmr-empty dmr-loading").mark(self._empty_marker)
                    if not loaded:
                        ui.spinner(size="16px", color=None).props("aria-hidden=true").classes("dmr-loading-spinner")

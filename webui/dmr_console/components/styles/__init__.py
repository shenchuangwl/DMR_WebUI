"""页面样式片段（v3）。每个页面组一个子模块（例如 ``overview.py``），内容只有一个 ``CSS = \"\"\"…\"\"\"`` 字符串常量；
这里按子模块名的字母序拼接，接在 ``theme.CSS`` 后面一起进 ``STYLE_TAG``（``add_head_html`` 仍只放 ``STYLE_TAG``）。

规则与主题 CSS 相同（``tests/console/test_console_v3_styles.py`` 检查）：不写 ``url(``、不写 ``content:``；每个选择器都要带
``dmr-`` 类名（不得改全局元素或 Quasar 组件的默认样式）；颜色一律用令牌 ``var(--dmr-*)``。纯逻辑模块，不导入 nicegui。
"""
from __future__ import annotations

import pkgutil
from importlib import import_module


def fragments() -> list[str]:
    return sorted(info.name for info in pkgutil.iter_modules(__path__) if not info.name.startswith("_"))


def page_css() -> str:
    parts: list[str] = []
    for name in fragments():
        css = getattr(import_module(f"{__name__}.{name}"), "CSS", "")
        if not isinstance(css, str):
            raise ValueError(f"styles.{name}: CSS 必须是字符串")
        parts.append(f"\n/* styles.{name} */\n{css.strip()}\n")
    return "".join(parts)

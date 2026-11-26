"""v3 页面样式片段（dmr_console/components/styles）：自动并入 STYLE_TAG；规则与主题 CSS 相同。"""
from __future__ import annotations

import re
from importlib import import_module

from dmr_console.components import styles, theme

COMMENT = re.compile(r"/\*.*?\*/", re.S)


def selectors(css: str) -> list[str]:
    """所有普通规则的选择器（@media 等块的内层规则也算；@ 规则本身不算）。"""
    text = COMMENT.sub("", css)
    out: list[str] = []
    for match in re.finditer(r"([^{}]+)\{", text):
        head = match.group(1).strip()
        if not head or head.startswith("@"):
            continue
        out.extend(part.strip() for part in head.split(",") if part.strip())
    return out


def problems(name: str, css: str) -> list[str]:
    found = []
    flat = COMMENT.sub("", css).replace(" ", "")
    for bad in ("url(", "content:"):
        if bad in flat:
            found.append(f"{name}: 含 {bad}")
    for selector in selectors(css):
        if "dmr-" not in selector and not re.fullmatch(r"(from|to|\d+%)", selector):
            found.append(f"{name}: 选择器不带 dmr- 类名：{selector}")
    if re.search(r"#[0-9a-fA-F]{3,8}\b", COMMENT.sub("", css)):
        found.append(f"{name}: 写死了颜色（请用 var(--dmr-*) 令牌）")
    return found


def test_every_fragment_is_concatenated_into_the_style_tag_after_the_theme_css():
    tag = theme.STYLE_TAG
    assert tag.startswith("<style>") and tag.endswith("</style>")
    assert tag.index(theme.CSS[:200]) == len("<style>")
    for name in styles.fragments():
        assert f"/* styles.{name} */" in tag


def test_every_fragment_obeys_the_css_rules():
    bad: list[str] = []
    for name in styles.fragments():
        css = import_module(f"dmr_console.components.styles.{name}").CSS
        bad += problems(name, css)
    assert bad == [], "\n".join(bad)


def test_the_rule_checker_itself_catches_violations():
    assert problems("x", ".dmr-a { color: var(--dmr-text); }") == []
    assert problems("x", "@media (max-width: 600px) { .dmr-a .q-btn { gap: 4px; } }") == []
    assert problems("x", "@keyframes dmr-pulse { from { opacity: 0; } to { opacity: 1; } }") == []
    assert any("url(" in p for p in problems("x", ".dmr-a { background: url(x.png); }"))
    assert any("content:" in p for p in problems("x", ".dmr-a::before { content: 'x'; }"))
    assert any("不带 dmr-" in p for p in problems("x", ".q-btn { color: var(--dmr-text); }"))
    assert any("写死" in p for p in problems("x", ".dmr-a { color: #fff; }"))

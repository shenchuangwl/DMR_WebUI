"""v3 非文本对比度（WCAG 1.4.11，W3-fix）：按 ``theme.CSS`` 的令牌计算，两种主题都要达标。

- 分段选择（主题三选一、语言、涨跌色、操作日志级别筛选）的当前项：2px 底条（``--dmr-selected-border``）对当前项底色与轨道底色
  不低于 v2 主题按钮的 4.47:1；1px 外描边（``--dmr-border-strong``）对轨道 ≥ 3:1。两者都放在 ``--dmr-btn-cue`` 里，聚焦环保留它们。
- plan §6 第 6 项：standard 输入框下划线、开关关态滑块对页面、开态滑块对轨道（以及两态轨道对页面）≥ 3:1。

只新增用例；页面级实测数值见 evidence/V3/W3-fix/nontext/。
"""
from __future__ import annotations

import re

V2_THEME_INDICATOR = 4.47  # v2 主题按钮选中态底条的对比度（G5 v2 实测），v3 不得低于它


def _css() -> str:
    from dmr_console.components.theme import CSS

    return CSS


def _tokens() -> dict[str, dict[str, str]]:
    """浅色 = ``:root, body.body--light`` 块；深色 = 浅色被 ``body.body--dark`` 块覆盖后的结果（与浏览器继承一致）。"""
    css = _css()

    def block(selector: str) -> dict[str, str]:
        start = css.index(selector + " {")
        body = css[start:css.index("}", start)]
        return dict(re.findall(r"--dmr-([a-z0-9-]+): (#[0-9a-f]{6})", body))

    light = block(":root, body.body--light")
    return {"light": light, "dark": {**light, **block("body.body--dark")}}


def _luminance(hex_colour: str) -> float:
    channels = [int(hex_colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _rule(selector: str) -> str:
    """顶层（不在 @media 块里、从行首开始）的那一条规则的声明部分。"""
    css = re.sub(r"/\*.*?\*/", "", _css(), flags=re.S)
    found = [m for m in re.finditer(r"(?m)^([^\s{}@][^{}]*)\{([^{}]*)\}", css) if m.group(1).strip() == selector]
    assert len(found) == 1, f"期望恰好一条 {selector!r} 规则，找到 {len(found)} 条"
    return found[0].group(2)


def test_the_current_segment_carries_a_brand_bar_and_a_strong_frame_kept_by_focus_rings():
    rule = _rule(".dmr-seg .q-btn.dmr-seg-current")
    assert "--dmr-btn-cue: inset 0 -2px 0 var(--dmr-selected-border), 0 0 0 1px var(--dmr-border-strong);" in rule
    assert "box-shadow: var(--dmr-btn-cue);" in rule
    dark = _rule("body.body--dark .dmr-seg .q-btn.dmr-seg-current")
    assert "box-shadow" not in dark and "--dmr-btn-cue" not in dark  # 深色只换底色，指示与浅色同一套令牌
    # 聚焦环在指示之外叠加（正文与页眉两条规则都先放 --dmr-btn-cue）
    assert _rule('.no-outline:not([tabindex="-1"]):focus-visible').strip().startswith("box-shadow: var(--dmr-btn-cue")
    assert _rule('.dmr-header .no-outline:not([tabindex="-1"]):focus-visible').strip().startswith("box-shadow: var(--dmr-btn-cue")
    assert re.search(r"@media \(forced-colors: active\) \{[^@]*\.dmr-seg \.q-btn\.dmr-seg-current \{ border-bottom: 2px solid; \}", _css())


def test_the_current_segment_indicator_meets_3_to_1_and_is_not_below_v2_in_both_themes():
    for scheme, token in _tokens().items():
        current_bg = token["surface-3"] if scheme == "dark" else token["surface"]
        track = token["surface-2"]
        bar = token["selected-border"]
        assert _contrast(bar, current_bg) >= V2_THEME_INDICATOR, (scheme, bar, current_bg)
        assert _contrast(bar, track) >= V2_THEME_INDICATOR, (scheme, bar, track)
        assert _contrast(token["border-strong"], track) >= 3, scheme


def _quasar_primary() -> dict[str, str]:
    """``--q-primary``（开关开态的轨道与描边取它）：浅色与深色各一条带 !important 的覆盖规则。"""
    css = _css()
    light = re.search(r"body, body\.body--light \{ --q-primary: (#[0-9a-f]{6}) !important;", css)
    dark = re.search(r"body\.body--dark \{ --q-primary: (#[0-9a-f]{6}) !important;", css)
    assert light and dark
    return {"light": light.group(1), "dark": dark.group(1)}


def test_standard_field_underlines_use_the_strong_border_token():
    assert _rule(".q-field--standard .q-field__control:before").strip() == "border-bottom-color: var(--dmr-border-strong);"
    for scheme, token in _tokens().items():
        for ground in ("surface", "bg"):
            assert _contrast(token["border-strong"], token[ground]) >= 3, (scheme, ground)


def test_toggle_thumbs_and_tracks_meet_3_to_1_in_both_states_and_themes():
    assert _rule(".q-toggle__inner--falsy .q-toggle__track").strip() == "opacity: 1; background: var(--dmr-border-strong);"
    assert _rule(".q-toggle__thumb:after").strip() == "box-shadow: 0 0 0 1px var(--dmr-border-strong);"
    assert _rule(".q-toggle__inner--truthy .q-toggle__track").strip() == "opacity: 1;"
    assert _rule(".q-toggle__inner--truthy .q-toggle__thumb:after").strip() == (
        "background-color: var(--dmr-surface); box-shadow: 0 0 0 1px currentColor;")
    primary = _quasar_primary()
    for scheme, token in _tokens().items():
        page = token["surface"]
        # 关：轨道对页面、白色滑块（Quasar）对轨道、滑块描边对页面
        assert _contrast(token["border-strong"], page) >= 3, scheme
        assert _contrast("#ffffff", token["border-strong"]) >= 3, scheme
        # 开：不透明的品牌色轨道对页面、表面色滑块对轨道（描边与轨道同色）
        assert _contrast(primary[scheme], page) >= 3, scheme
        assert _contrast(token["surface"], primary[scheme]) >= 3, scheme

"""选币名单页（W2-G3）的样式片段。v2 摘要的五行搬进指标块后，v2 的摘要类（dmr-wl-summary）与提示类（dmr-hint）仍在
那些元素上；这里让它们服从指标块的版式（不再画摘要那条左侧粗条，副行用指标块的字号）。"""
from __future__ import annotations

CSS = """
/* The validity value: the tile's own tone bar replaces the v2 summary bar next to the status text. */
.dmr-wl-summary .dmr-kpi__value.dmr-status-ok, .dmr-wl-summary .dmr-kpi__value.dmr-status-warn { border-left: 0; padding-left: 0; }
.dmr-wl-summary .dmr-kpi__sub.dmr-hint, .dmr-wl-summary .dmr-kpi__hint.dmr-hint { font-size: var(--dmr-fs-caption); line-height: 16px;
  color: var(--dmr-text-3); }
/* From 1280 up the validity tile is wider, so "Valid until: <date time> (<time left>)" stays on one line. */
@media (min-width: 1280px) { .dmr-kpi-grid.dmr-four-kpis.dmr-wl-summary {
  grid-template-columns: minmax(0, 1fr) minmax(0, 1.6fr) minmax(0, 1fr) minmax(0, 1fr); } }
/* A long invalid reason after the status wraps inside the tile instead of widening it. */
.dmr-wl-summary .dmr-kpi__value { overflow-wrap: anywhere; }
"""

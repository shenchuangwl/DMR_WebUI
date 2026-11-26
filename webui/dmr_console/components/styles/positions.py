"""持仓页（W2-G3）的样式片段；另含本组三页（持仓、操作日志、选币名单）共用的几条：分区跳转、表格面板、四格指标块、
接替 v2 小节标题的面板标题。只用 ``--dmr-*`` 令牌；断点与主题 CSS 相同（768 / 1024 / 1280 / 1440）。"""
from __future__ import annotations

CSS = """
/* ---------- G3 shared: panel titles that replaced a v2 section title keep its dmr-h2 class; the panel title size wins. */
.dmr-panel__title.dmr-h2 { margin: 0; font-size: 15px; line-height: 22px; font-weight: 650; color: var(--dmr-text); }
/* Four KPI tiles: four columns from 1024 up, two below (the kit default would leave 3 + 1 at 1024-1279). */
.dmr-kpi-grid.dmr-four-kpis { grid-template-columns: repeat(4, minmax(0, 1fr)); }
@media (max-width: 1023.98px) { .dmr-kpi-grid.dmr-four-kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
/* Section jump bar: in-page links (#element-id, native browser jump) with a count pill per section. */
.dmr-secnav { display: flex; flex-wrap: wrap; align-items: center; gap: 4px; width: 100%; padding: 4px; background: var(--dmr-surface);
  border: 1px solid var(--dmr-border); border-radius: var(--dmr-radius-l); box-shadow: var(--dmr-elev-1); }
.dmr-secnav .dmr-secnav__link { display: inline-flex; align-items: center; gap: 8px; min-height: 34px; padding: 0 10px 0 12px;
  border-radius: 8px; color: var(--dmr-text-2); text-decoration: none; font-size: var(--dmr-fs-hint); font-weight: 600; white-space: nowrap; }
.dmr-secnav .dmr-secnav__link:hover { background: var(--dmr-surface-2); color: var(--dmr-text); opacity: 1; }
.dmr-secnav .dmr-secnav__link:focus-visible { outline: 2px solid var(--dmr-focus); outline-offset: 0; }
.dmr-secnav__count { min-width: 22px; padding: 0 7px; border-radius: var(--dmr-radius-pill); font-size: var(--dmr-fs-caption); line-height: 20px;
  font-weight: 700; text-align: center; color: var(--dmr-text-2); background: var(--dmr-surface-3); }
.dmr-secnav__count.dmr-secnav__count--danger { color: var(--dmr-tone-danger-fg); background: var(--dmr-tone-danger-bg);
  box-shadow: inset 0 0 0 1px var(--dmr-tone-danger-bar); }
.dmr-secnav__count.dmr-secnav__count--warn { color: var(--dmr-tone-warn-fg); background: var(--dmr-tone-warn-bg);
  box-shadow: inset 0 0 0 1px var(--dmr-tone-warn-bar); }
/* Grid panels (flush body): the grid drops its own frame inside the card and keeps the card's bottom corners; the empty
   line, the loading line and an error line keep a margin from the card edge. */
.dmr-gridpanel > .dmr-panel__body .nicegui-aggrid { --ag-wrapper-border: none; --ag-wrapper-border-radius: 0 0 9px 9px; }
.dmr-gridpanel > .dmr-panel__body > .nicegui-column > .dmr-empty,
.dmr-gridpanel > .dmr-panel__body > .nicegui-column > .dmr-loading-slot { margin: 12px 16px; }
.dmr-gridpanel > .dmr-panel__body > .dmr-part-errors:not(:empty) { margin: 12px 16px 0; }
/* Wrapped long-text cells (legacy #7): 18px lines inside the 34px row grid, full text visible. */
.dmr-gridpanel .ag-cell-wrap-text { line-height: 18px; padding-top: 7px; padding-bottom: 7px; word-break: break-word; }

/* ---------- Positions page */
/* Six KPI tiles: six columns from 1440, three at 1024-1439, two below 1024. */
.dmr-kpi-grid.dmr-pos-kpis { grid-template-columns: repeat(3, minmax(0, 1fr)); }
@media (min-width: 1440px) { .dmr-kpi-grid.dmr-pos-kpis { grid-template-columns: repeat(6, minmax(0, 1fr)); } }
@media (max-width: 1023.98px) { .dmr-kpi-grid.dmr-pos-kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
/* A KPI value with its unit after it (same pattern as the top bar's "Equity 1,008.64 USDT"). */
.dmr-kpi__valrow { display: flex; flex-wrap: wrap; align-items: baseline; column-gap: 6px; min-width: 0; }
.dmr-kpi__valrow > .dmr-kpi__value { min-width: 0; }
.dmr-kpi__unit { font-size: var(--dmr-fs-caption); line-height: 16px; font-weight: 600; color: var(--dmr-text-3); }
/* The two operation panels sit side by side from 1280 up. */
.dmr-pos-ops { display: grid; grid-template-columns: minmax(0, 1fr); gap: var(--dmr-space-4); width: 100%; align-items: start; }
@media (min-width: 1280px) { .dmr-pos-ops { grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); } }
/* Operation rows: one full-width row per position with a hairline between rows; the name takes the free width so the
   button group lines up at the right edge; a name too long for one line with its buttons keeps its own line and the
   whole group wraps below it, still right-aligned (never one button per line); a disable reason takes its own line. */
.dmr-pos-oplist.nicegui-column { gap: 0; }
.dmr-pos-oprow.nicegui-row { width: 100%; flex-wrap: wrap; row-gap: 6px; padding: 9px 0; border-top: 1px dashed var(--dmr-border); }
.dmr-pos-oprow.nicegui-row > .dmr-pos-opbtns { flex: none; margin-left: auto; }
.dmr-pos-oprow.nicegui-row:first-child { border-top: 0; padding-top: 2px; }
.dmr-rowops .dmr-pos-oprow > .dmr-rowop-name { flex: 1 1 auto; min-width: 0; }
.dmr-pos-oprow > .dmr-reason:not(:empty) { flex: 1 1 100%; }
.dmr-pos-oprow > .dmr-reason:empty { display: none; }
/* Sections: a group panel with rows (and the unprotected and order panels) spans the full width; empty group panels sit
   side by side as compact cards. The jump target clears the fixed header (NiceGUI keeps scroll-padding-top in sync). */
.dmr-pos-section { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(100%, 320px), 1fr)); gap: var(--dmr-space-4);
  width: 100%; scroll-margin-top: var(--dmr-space-4); }
.dmr-pos-section > .dmr-pos-group--rows, .dmr-pos-section > .dmr-pos-wide, .dmr-pos-section > .dmr-panel:only-child { grid-column: 1 / -1; }
/* Methodology notes: one line each with a quiet left rule. */
.dmr-pos-method > .dmr-panel__body { gap: 6px; }
.dmr-pos-method .dmr-pos-method__item { padding-left: 10px; border-left: 2px solid var(--dmr-border-strong); }
"""

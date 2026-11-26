"""样式片段（v3 W2-G1）：总览页（工作台）。余量条、语义小表格、多空标签、口径说明等与风险中心共用的样式在 ``risk.py``。
只用 ``var(--dmr-*)`` 令牌；浅色、深色、窄屏都由令牌与断点照顾。"""

CSS = """
/* ---- overview: page header refresh button (secondary, text level: no icon, P-93) */
.q-btn.dmr-ov-refresh { min-height: 30px; padding: 0 12px; border: 1px solid var(--dmr-border-strong); border-radius: var(--dmr-radius-m);
  background: var(--dmr-surface); color: var(--dmr-action-text); font-size: var(--dmr-fs-hint); font-weight: 600; }

/* ---- overview: six KPI tiles on wide screens (3 / 2 columns below, same as the risk page) */
.dmr-kpi-grid.dmr-ov-kpis { grid-template-columns: repeat(6, minmax(0, 1fr)); }
.dmr-lost .dmr-ov-kpis .dmr-kpi { background-image: repeating-linear-gradient(135deg, var(--dmr-stale-hatch) 0 2px, transparent 2px 8px); }

/* ---- overview: unified operations panel - five equal cards on one row (3 + 2 below 1024, 2 + 2 + 1 on phones; the
   model switch card fills the last row) */
.dmr-ops.dmr-ov-ops { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: var(--dmr-space-4); }
.dmr-op.dmr-ov-op { min-width: 0; padding: 12px 14px; background: var(--dmr-surface-2); border-color: var(--dmr-border); box-shadow: none; }
.dmr-op.dmr-ov-op .q-btn { align-self: flex-start; max-width: 100%; }
.dmr-op.dmr-ov-op .q-btn .q-btn__content { flex-wrap: nowrap; text-align: left; }
.dmr-op.dmr-ov-op .q-btn .q-btn__content > .block { white-space: normal; }
.dmr-op.dmr-ov-op.dmr-ov-op--close_all { box-shadow: inset 3px 0 0 var(--dmr-tone-danger-bar); }
.dmr-ov-recover-message:empty { display: none; }
.dmr-ov-recover-message { max-width: 420px; overflow-wrap: anywhere; }
.dmr-lost .dmr-ov-op { background-image: repeating-linear-gradient(135deg, var(--dmr-stale-hatch) 0 2px, transparent 2px 8px); }

/* ---- overview: headroom and position snapshot side by side */
.dmr-ov-split { display: grid; grid-template-columns: minmax(0, 5fr) minmax(0, 7fr); gap: var(--dmr-space-4); align-items: start; width: 100%; }
.dmr-ov-count { font-size: var(--dmr-fs-caption); line-height: 16px; color: var(--dmr-text-3); white-space: nowrap; }
.dmr-ov-snapshot .dmr-mt__td { padding-top: 10px; padding-bottom: 10px; }
.dmr-ov-snapshot .dmr-mt__th:first-child, .dmr-ov-snapshot .dmr-mt__td:first-child { padding-left: 16px; }
.dmr-ov-snapshot .dmr-mt__th:last-child, .dmr-ov-snapshot .dmr-mt__td:last-child { padding-right: 16px; }

/* ---- overview: allowed-operations ledger inside a flush panel (the panel draws the frame) */
.dmr-ov-allowed-panel .q-table__container.dmr-ledger { border: 0; box-shadow: none; border-radius: 0 0 var(--dmr-radius-l) var(--dmr-radius-l); }
.dmr-ov-allowed-panel .dmr-ledger .q-table thead tr:first-child th { border-top: 0; }

@media (max-width: 1439.98px) {
  .dmr-kpi-grid.dmr-ov-kpis { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@media (max-width: 1279.98px) {
  .dmr-ov-split { grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); }
  .dmr-ops.dmr-ov-ops { gap: var(--dmr-space-3); }
  .dmr-op.dmr-ov-op { padding: 10px; }
  .dmr-op.dmr-ov-op .q-btn { padding-left: 10px; padding-right: 10px; }
}
@media (max-width: 1023.98px) {
  .dmr-kpi-grid.dmr-ov-kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .dmr-ov-split { grid-template-columns: minmax(0, 1fr); }
  .dmr-ops.dmr-ov-ops { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .dmr-op.dmr-ov-op.dmr-ov-op--switch { grid-column: span 2; }
}
@media (max-width: 767.98px) {
  .dmr-ops.dmr-ov-ops { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .dmr-op.dmr-ov-op.dmr-ov-op--switch { grid-column: 1 / -1; }
  .dmr-ov-snapshot .dmr-mt__th:first-child, .dmr-ov-snapshot .dmr-mt__td:first-child { padding-left: 12px; }
  .dmr-ov-snapshot .dmr-mt__th:last-child, .dmr-ov-snapshot .dmr-mt__td:last-child { padding-right: 12px; }
}
"""

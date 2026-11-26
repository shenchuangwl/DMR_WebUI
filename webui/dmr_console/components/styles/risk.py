"""样式片段（v3 W2-G1）：风险中心页，以及它与总览共用的局部组件（余量条列表、语义小表格、状态列表、口径说明、多空标签、
面板里的表格）。只用 ``var(--dmr-*)`` 令牌；浅色、深色、窄屏都由令牌与断点照顾。"""

CSS = """
/* ---- shared: headroom list (kit meter + tone icon + meta line); tone comes from the status-bar item of the same name */
.dmr-hr-list { display: flex; flex-direction: column; min-width: 0; }
.dmr-hr-items { display: flex; flex-direction: column; min-width: 0; }
.dmr-meter.dmr-hr { gap: 6px; padding: 10px 0; border-bottom: 1px dashed var(--dmr-border); }
.dmr-meter.dmr-hr:first-child { padding-top: 0; }
.dmr-meter.dmr-hr:last-child { padding-bottom: 0; border-bottom: 0; }
.dmr-hr .dmr-meter__head { flex-wrap: wrap; align-items: center; gap: 2px var(--dmr-space-3); }
.dmr-hr__icon { flex: 0 0 auto; font-size: 16px; color: var(--dmr-tone-unknown-bar); }
.dmr-hr .dmr-meter__label { flex: 1 1 auto; font-size: var(--dmr-fs-hint); line-height: 18px; font-weight: 500; color: var(--dmr-text-2); }
.dmr-hr .dmr-meter__value { margin-left: auto; font-size: var(--dmr-fs-hint); line-height: 18px; white-space: normal; text-align: right;
  overflow-wrap: anywhere; }
.dmr-hr .dmr-meter__track { height: 8px; }
.dmr-hr__meta { font-size: var(--dmr-fs-caption); line-height: 16px; color: var(--dmr-text-3); }
.dmr-meter--ok .dmr-hr__icon { color: var(--dmr-tone-ok-bar); }
.dmr-meter--info .dmr-hr__icon { color: var(--dmr-tone-info-bar); }
.dmr-meter--warn .dmr-hr__icon { color: var(--dmr-tone-warn-bar); }
.dmr-meter--danger .dmr-hr__icon { color: var(--dmr-tone-danger-bar); }
.dmr-hr.dmr-meter--warn .dmr-meter__value { color: var(--dmr-warn-text); }
.dmr-hr.dmr-meter--danger .dmr-meter__value { color: var(--dmr-danger-text); font-weight: 700; }

/* ---- shared: compact semantic table (overview position snapshot, exposure table) */
.dmr-mt-wrap { width: 100%; min-width: 0; overflow-x: auto; }
.dmr-mt-wrap.dmr-mt-wrap--boxed { border: 1px solid var(--dmr-border); border-radius: var(--dmr-radius-m); }
.dmr-mt { width: 100%; border-collapse: collapse; font-size: 13px; line-height: 18px; font-variant-numeric: tabular-nums; }
.dmr-mt__th { padding: 8px 12px; font-size: var(--dmr-fs-caption); line-height: 16px; font-weight: 600; color: var(--dmr-text-2);
  background: var(--dmr-surface-2); border-bottom: 1px solid var(--dmr-border); white-space: nowrap; }
.dmr-mt__td { padding: 8px 12px; color: var(--dmr-text); border-bottom: 1px solid var(--dmr-border); vertical-align: middle; }
.dmr-mt tbody tr:last-child > .dmr-mt__td { border-bottom: 0; }
.dmr-mt tbody tr:hover > .dmr-mt__td { background: var(--dmr-row-hover-bg); }
.dmr-mt--left { text-align: left; }
.dmr-mt--right { text-align: right; white-space: nowrap; }
.dmr-mt__strong { font-weight: 600; color: var(--dmr-text); }
.dmr-mt__sub { display: block; font-size: var(--dmr-fs-caption); line-height: 16px; color: var(--dmr-text-3); }
.dmr-lost .dmr-mt tbody tr { background-image: repeating-linear-gradient(135deg, var(--dmr-stale-hatch) 0 2px, transparent 2px 8px); }

/* ---- shared: long / short tags (follow the up/down habit: long = up colour, short = down colour) */
.dmr-side { display: inline-flex; align-items: center; padding: 1px 8px; border-radius: var(--dmr-radius-s); font-size: var(--dmr-fs-caption);
  line-height: 18px; font-weight: 600; white-space: nowrap; color: var(--dmr-text-2); background: var(--dmr-surface-2); }
.dmr-side.dmr-side--long { color: var(--dmr-up); background: var(--dmr-up-bg); }
.dmr-side.dmr-side--short { color: var(--dmr-down); background: var(--dmr-down-bg); }

/* ---- shared: status list with tone icons (risk page "trading limits and run gate") */
.dmr-sl { display: flex; flex-direction: column; margin: 0; min-width: 0; }
.dmr-sl__item { display: flex; align-items: flex-start; gap: 4px var(--dmr-space-5); padding: 9px 0;
  border-bottom: 1px dashed var(--dmr-border); }
.dmr-sl__item:first-child { padding-top: 0; }
.dmr-sl__item:last-child { padding-bottom: 0; border-bottom: 0; }
.dmr-sl__term { display: inline-flex; align-items: center; gap: 6px; flex: 0 0 auto; margin: 0; font-size: var(--dmr-fs-hint); line-height: 18px;
  font-weight: 500; color: var(--dmr-text-2); }
.dmr-sl__icon { font-size: 16px; color: var(--dmr-tone-unknown-bar); }
.dmr-sl__desc { display: flex; flex-direction: column; align-items: flex-end; gap: 2px; min-width: 0; margin: 0 0 0 auto; text-align: right; }
.dmr-sl__value { font-size: var(--dmr-fs-hint); line-height: 18px; font-weight: 600; color: var(--dmr-text); overflow-wrap: anywhere; }
.dmr-sl__detail { font-size: var(--dmr-fs-caption); line-height: 16px; color: var(--dmr-text-3); overflow-wrap: anywhere; }
.dmr-sl__item--ok .dmr-sl__icon { color: var(--dmr-tone-ok-bar); }
.dmr-sl__item--info .dmr-sl__icon { color: var(--dmr-tone-info-bar); }
.dmr-sl__item--warn .dmr-sl__icon { color: var(--dmr-tone-warn-bar); }
.dmr-sl__item--warn .dmr-sl__value { color: var(--dmr-warn-text); }
.dmr-sl__item--danger .dmr-sl__icon { color: var(--dmr-tone-danger-bar); }
.dmr-sl__item--danger .dmr-sl__value { color: var(--dmr-danger-text); font-weight: 700; }
.dmr-sl__item--unknown .dmr-sl__value { color: var(--dmr-text-2); }

/* ---- shared: methodology notes, panel body states, tables inside flush panels */
.dmr-notes { display: flex; flex-direction: column; gap: 6px; margin: 0; padding-left: 18px; }
.dmr-notes__item { font-size: var(--dmr-fs-hint); line-height: 20px; color: var(--dmr-text-2); }
.dmr-box-state { display: flex; flex-direction: column; min-width: 0; }
.dmr-box-state.dmr-box-pad { padding: 14px 16px; }
.dmr-grid-panel .nicegui-aggrid { --ag-wrapper-border: none; --ag-wrapper-border-radius: 0; }
.dmr-grid-panel .ag-root-wrapper { border: 0; border-radius: 0 0 var(--dmr-radius-l) var(--dmr-radius-l); }
.dmr-grid-panel .dmr-empty { margin: 14px 16px; }
.dmr-grid-panel .dmr-loading-slot { margin: 14px 16px; }
.dmr-grid-panel .dmr-loading-slot > .dmr-empty { margin: 0; }
.dmr-lost .dmr-hr, .dmr-lost .dmr-sl__item { background-image: repeating-linear-gradient(135deg, var(--dmr-stale-hatch) 0 2px, transparent 2px 8px); }

/* ---- risk page */
.dmr-kpi-grid.dmr-rk-kpis { grid-template-columns: repeat(6, minmax(0, 1fr)); }
.dmr-lost .dmr-rk-kpis .dmr-kpi { background-image: repeating-linear-gradient(135deg, var(--dmr-stale-hatch) 0 2px, transparent 2px 8px); }
.dmr-rk-split { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: var(--dmr-space-4); width: 100%; }
.dmr-rk-exposure { display: grid; grid-template-columns: minmax(0, 7fr) minmax(0, 5fr); gap: var(--dmr-space-5); align-items: start; width: 100%; }
.dmr-rk-chart-box { min-width: 0; }
.nicegui-echart.dmr-chart-surface.dmr-rk-chart { height: 200px; }
.dmr-rk-dist--danger { color: var(--dmr-danger-text); font-weight: 700; }
.dmr-rk-dist--warn { color: var(--dmr-warn-text); font-weight: 600; }
.dmr-rk-dist--ok { color: var(--dmr-tone-ok-fg); }
.dmr-rk-dist--unknown { color: var(--dmr-text-3); }
@media (max-width: 1439.98px) {
  .dmr-kpi-grid.dmr-rk-kpis { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@media (max-width: 1279.98px) {
  .dmr-rk-exposure { grid-template-columns: minmax(0, 1fr); }
}
@media (max-width: 1023.98px) {
  .dmr-kpi-grid.dmr-rk-kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .dmr-rk-split { grid-template-columns: minmax(0, 1fr); }
}
@media (max-width: 767.98px) {
  .dmr-mt__th, .dmr-mt__td { padding: 7px 8px; }
  .dmr-sl__item { flex-direction: column; align-items: stretch; }
  .dmr-sl__desc { align-items: flex-start; margin-left: 0; text-align: left; }
}
"""

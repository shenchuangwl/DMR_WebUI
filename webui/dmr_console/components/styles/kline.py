"""K 线页的样式片段（W2-G4）：工具条卡片、图表面板与摘要栏的版面（宽 ≥ 1280 摘要栏在右；更窄时排在图表下面，768 以上两列）。
规则同主题 CSS：只用令牌，不写死颜色；不写 url( 与 content:；每个选择器都带 dmr- 类名。"""
from __future__ import annotations

CSS = """
/* K-line page (W2-G4). Toolbar: one card holding the symbol / timeframe / view fields and the held-symbol quick picks. */
.dmr-kline-toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: var(--dmr-space-3) var(--dmr-space-6);
  width: 100%; box-sizing: border-box; padding: 6px 16px 8px; background: var(--dmr-surface); border: 1px solid var(--dmr-border);
  border-radius: var(--dmr-radius-l); box-shadow: var(--dmr-elev-1); }
.dmr-kline-toolbar__fields { display: flex; flex-wrap: wrap; align-items: flex-end; gap: var(--dmr-space-3) var(--dmr-space-4); min-width: 0; }
.dmr-kline-toolbar .q-field.dmr-kline-tf { width: 128px; }
.dmr-kline-quick { display: flex; flex-wrap: wrap; align-items: center; gap: var(--dmr-space-2) var(--dmr-space-3); min-width: 0; }
.dmr-kline-quick__label { font-size: var(--dmr-fs-caption); line-height: 16px; color: var(--dmr-text-3); white-space: nowrap; }
.dmr-kline-quick__list { display: flex; flex-wrap: wrap; gap: var(--dmr-space-2); min-width: 0; }
.dmr-kline-quick .q-btn.dmr-kline-quick__btn { min-height: 26px; padding: 0 10px; border: 1px solid var(--dmr-border); border-radius: var(--dmr-radius-pill);
  font-size: var(--dmr-fs-caption); font-weight: 600; letter-spacing: .2px; color: var(--dmr-action-text); background: var(--dmr-surface);
  font-variant-numeric: tabular-nums; }
.dmr-kline-quick .q-btn.dmr-kline-quick__btn:hover { background: var(--dmr-brand-soft); border-color: var(--dmr-brand-border); }
/* Chart panel + summary column. The chart sits flush in its panel (the panel draws the frame, so the chart drops its own
   border); the kernel-lost hatch and dashed outline on .dmr-chart-surface still apply. */
.dmr-kline-layout { display: grid; grid-template-columns: minmax(0, 1fr); gap: var(--dmr-space-4); align-items: start; width: 100%; }
.dmr-kline-side { display: grid; grid-template-columns: minmax(0, 1fr); gap: var(--dmr-space-4); align-items: start; min-width: 0; }
.dmr-kline-chart-panel .nicegui-echart.dmr-chart-surface { border: 0; border-radius: 0 0 var(--dmr-radius-l) var(--dmr-radius-l);
  height: clamp(420px, calc(100vh - 330px), 640px); }
.dmr-kline-chart-panel .dmr-panel__title { font-variant-numeric: tabular-nums; }
.dmr-kline-empty { display: flex; flex-direction: column; align-items: center; gap: 10px; padding: 48px 24px; }
.dmr-kline-empty__icon { padding: 10px; font-size: 30px; border-radius: 12px; color: var(--dmr-text-3); background: var(--dmr-surface-2); }
.dmr-kline-empty > .dmr-empty { align-self: center; max-width: 520px; text-align: center; }
/* Summary column: compact KPI tiles (always two columns), key/value rows with tabular, right-aligned numbers. */
.dmr-kline-side .dmr-kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: var(--dmr-space-3); }
.dmr-kline-side .dmr-kpi { padding: 10px 12px; gap: 2px; background: var(--dmr-surface-2); box-shadow: none; }
.dmr-kline-side .dmr-kpi__value { font-size: 18px; line-height: 24px; letter-spacing: 0; }
.dmr-kline-note { font-size: var(--dmr-fs-caption); line-height: 17px; color: var(--dmr-text-3); }
.dmr-kline-list { display: flex; flex-direction: column; min-width: 0; }
.dmr-kline-item { display: flex; flex-direction: column; gap: 2px; padding: 10px 0; border-top: 1px solid var(--dmr-border); min-width: 0; }
.dmr-kline-item:first-child { padding-top: 0; border-top: 0; }
.dmr-kline-item.dmr-kline-item--danger { padding-left: 10px; box-shadow: inset 3px 0 0 var(--dmr-tone-danger-bar); }
.dmr-kline-item__head { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 8px; margin-bottom: 4px; min-width: 0; }
.dmr-kline-item__id { font-size: var(--dmr-fs-caption); line-height: 16px; color: var(--dmr-text-3); }
.dmr-kline-item__meta { font-size: var(--dmr-fs-caption); line-height: 16px; color: var(--dmr-text-2); }
.dmr-kline-item__pnl { margin-left: auto; font-size: var(--dmr-fs-body); line-height: 20px; font-weight: 700; }
.dmr-kline-kv { display: flex; align-items: baseline; gap: var(--dmr-space-4); min-width: 0; }
.dmr-kline-kv__label { flex: 0 0 auto; font-size: var(--dmr-fs-caption); line-height: 18px; color: var(--dmr-text-2); }
.dmr-kline-kv__value { min-width: 0; margin-left: auto; font-size: var(--dmr-fs-hint); line-height: 18px; font-weight: 600; text-align: right;
  overflow-wrap: anywhere; }
@media (min-width: 768px) and (max-width: 1279.98px) {
  .dmr-kline-side { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (min-width: 1280px) {
  .dmr-kline-layout { grid-template-columns: minmax(0, 1fr) 320px; }
}
@media (min-width: 1440px) {
  .dmr-kline-layout { grid-template-columns: minmax(0, 1fr) 340px; }
}
@media (max-width: 767.98px) {
  .dmr-kline-toolbar { padding: 6px 12px 8px; }
  .dmr-kline-chart-panel .nicegui-echart.dmr-chart-surface { height: 420px; }
}
"""

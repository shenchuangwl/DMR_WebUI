"""统计页（收益分析，v3 W2-G2）的样式片段。选择器都限定在本页的 ``dmr-stats-*`` 类里，颜色只用令牌。"""
from __future__ import annotations

CSS = """
/* 统计区间工具条：日期、查询与「当前区间」同一行，窄屏换行 */
.dmr-stats-toolbar > .dmr-panel__body { padding: 8px 16px 10px; gap: var(--dmr-space-2); }
.dmr-stats-toolbar .dmr-toolbar__row { flex-wrap: wrap; align-items: flex-end; gap: var(--dmr-space-2) var(--dmr-space-3); width: 100%; }
.dmr-stats-toolbar .dmr-toolbar__row > .q-btn { margin-bottom: 4px; }
.dmr-stats-toolbar .dmr-toolbar__note { margin: 0 0 6px auto; padding: 3px 10px; border: 1px solid var(--dmr-border);
  border-radius: var(--dmr-radius-pill); background: var(--dmr-surface-2); color: var(--dmr-text-2);
  font-size: var(--dmr-fs-caption); line-height: 18px; white-space: nowrap; font-variant-numeric: tabular-nums; }

/* 三个大数字：与指标块同一套卡片语言 */
.dmr-stats-headline .dmr-stats-big { padding: 16px 20px 14px; }
.dmr-stats-headline .dmr-big-label { font-size: var(--dmr-fs-caption); line-height: 16px; font-weight: 600; color: var(--dmr-text-2); }

/* 绩效明细：面板内的格子用浅底、不再套描边 */
.dmr-stats-details-panel .dmr-stats-detail { background: var(--dmr-surface-2); border-color: transparent; padding: 10px 14px; }
.dmr-stats-details-panel .dmr-stats-detail__label { font-size: var(--dmr-fs-caption); line-height: 16px; color: var(--dmr-text-2); }
.dmr-stats-mixed .dmr-stats-detail { background: var(--dmr-surface-2); border-color: transparent; padding: 10px 14px; }

/* 派生指标：宽屏 5 列一行；平板 3 列；手机 2 列 */
.dmr-kpi-grid.dmr-stats-derived-grid { grid-template-columns: repeat(5, minmax(0, 1fr)); }
.dmr-stats-derived .dmr-panel__actions { gap: var(--dmr-space-2); flex-wrap: wrap; }

/* 图表：累计整行，每日与分布并排，按合约整行 */
.dmr-stats-charts { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: var(--dmr-space-4); width: 100%; }
.dmr-stats-chart-panel--equity, .dmr-stats-chart-panel--symbol { grid-column: 1 / -1; }
.dmr-stats-chart-panel > .dmr-panel__body { padding: 8px 12px 10px; }
.dmr-stats-chart-slot { width: 100%; min-width: 0; }
.nicegui-echart.dmr-stats-chart { width: 100%; height: 260px; }
.nicegui-echart.dmr-stats-chart--equity { height: 340px; }
.dmr-stats-chart-slot > .dmr-skeleton--block { min-height: 220px; }

/* 分组表与混合仓的标题：v2 的 dmr-h2 类留着，字号回到面板标题 */
.dmr-stats-group .dmr-panel__title.dmr-h2, .dmr-stats-mixed .dmr-panel__title.dmr-h2 { font-size: 15px; line-height: 22px; font-weight: 650; }
.dmr-stats-mixed .dmr-hint { font-variant-numeric: tabular-nums; }

/* 口径说明 */
.dmr-stats-method .dmr-method-list { display: flex; flex-direction: column; gap: 6px; margin: 0; padding-left: 18px; list-style: disc; }
.dmr-stats-method .dmr-method-list > li { max-width: 120ch; font-size: var(--dmr-fs-hint); line-height: 20px; color: var(--dmr-text-2); }
.dmr-stats-method .dmr-method-list > li::marker { color: var(--dmr-text-3); }

@media (max-width: 1279.98px) {
  .dmr-kpi-grid.dmr-stats-derived-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@media (max-width: 1023.98px) {
  .dmr-stats-details-panel .dmr-detail-grid, .dmr-stats-mixed .dmr-detail-grid { grid-template-columns: repeat(4, minmax(0, 1fr)); }
  .dmr-stats-charts { grid-template-columns: minmax(0, 1fr); }
  .nicegui-echart.dmr-stats-chart--equity { height: 300px; }
}
@media (max-width: 767.98px) {
  .dmr-kpi-grid.dmr-stats-derived-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .dmr-stats-toolbar .dmr-toolbar__row > .q-field { flex: 1 1 calc(50% - 6px); width: auto; min-width: 0; }
  .dmr-stats-toolbar .dmr-toolbar__note { margin-left: 0; white-space: normal; }
  .dmr-big-row.dmr-stats-headline { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: var(--dmr-space-2); }
  .dmr-stats-headline .dmr-stats-big { min-width: 0; padding: 10px 12px; }
  .dmr-stats-headline .dmr-big-value { font-size: 20px; line-height: 26px; letter-spacing: -.2px; overflow-wrap: anywhere; }
  .dmr-stats-details-panel .dmr-detail-grid, .dmr-stats-mixed .dmr-detail-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: var(--dmr-space-2); }
  .nicegui-echart.dmr-stats-chart { height: 240px; }
  .nicegui-echart.dmr-stats-chart--equity { height: 280px; }
}
/* 400 以下两个日期框各占一行：半行放不下「开始日期（年-月-日）」这类空态标签（G5 N4：320 宽截掉 8px） */
@media (max-width: 399.98px) {
  .dmr-stats-toolbar .dmr-toolbar__row > .q-field.dmr-w-date { flex-basis: 100%; }
}
"""

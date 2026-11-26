"""逐笔交易页（v3 W2-G2）的样式片段。选择器都限定在本页的 ``dmr-trades-*`` 类里，颜色只用令牌。"""
from __future__ import annotations

CSS = """
/* 筛选工具条：六个筛选与查询一行排开，窄屏换行 */
.dmr-trades-toolbar > .dmr-panel__body { padding: 8px 16px 10px; gap: var(--dmr-space-2); }
.dmr-trades-toolbar .dmr-toolbar__row { flex-wrap: wrap; align-items: flex-end; gap: var(--dmr-space-2) var(--dmr-space-3); width: 100%; }
.dmr-trades-toolbar .dmr-toolbar__row > .q-btn { margin-bottom: 4px; }
.dmr-trades-toolbar .q-field.dmr-w-select { width: 136px; }

/* 结果摘要条：左边是「已加载」的行算出的数，右边是内核给的符合条件总笔数，两者分开 */
.dmr-trades-sum { display: flex; flex-wrap: wrap; align-items: center; gap: var(--dmr-space-3) var(--dmr-space-6); width: 100%;
  padding: 12px 16px; background: var(--dmr-surface); border: 1px solid var(--dmr-border); border-radius: var(--dmr-radius-l);
  box-shadow: var(--dmr-elev-1); }
.dmr-trades-sum__main { display: flex; flex-wrap: wrap; align-items: center; gap: var(--dmr-space-3) var(--dmr-space-6); min-width: 0; }
.dmr-trades-sum__lead { padding-right: var(--dmr-space-5); border-right: 1px solid var(--dmr-border); font-size: 15px; line-height: 22px;
  font-weight: 650; color: var(--dmr-text); font-variant-numeric: tabular-nums; white-space: nowrap; }
.dmr-trades-sum__item { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.dmr-trades-sum__label { font-size: var(--dmr-fs-caption); line-height: 16px; font-weight: 500; color: var(--dmr-text-2); white-space: nowrap; }
.dmr-trades-sum__value { font-size: var(--dmr-fs-section); line-height: 22px; font-weight: 650; white-space: nowrap; }  /* 颜色留给 dmr-val--* */
.dmr-trades-sum__total { display: flex; flex-direction: column; align-items: flex-end; gap: 2px; margin-left: auto; text-align: right; }
.dmr-trades-sum .dmr-trades-sum__count { font-size: var(--dmr-fs-body); line-height: 22px; font-weight: 600; color: var(--dmr-text);
  font-variant-numeric: tabular-nums; }
.dmr-trades-sum__hint { flex: 1 0 100%; padding: 6px 10px; border-radius: var(--dmr-radius-m); background: var(--dmr-tone-warn-bg);
  color: var(--dmr-tone-warn-fg); font-size: var(--dmr-fs-hint); line-height: 18px; }

@media (max-width: 767.98px) {
  .dmr-trades-toolbar .dmr-toolbar__row > .q-field { flex: 1 1 calc(50% - 6px); width: auto; min-width: 0; }
  .dmr-trades-toolbar .q-field.dmr-w-symbol { flex-basis: 100%; }
  .dmr-trades-sum { padding: 12px; gap: var(--dmr-space-3); }
  .dmr-trades-sum__main { gap: var(--dmr-space-3) var(--dmr-space-5); }
  .dmr-trades-sum__lead { flex: 1 0 100%; padding-right: 0; border-right: 0; }
  .dmr-trades-sum__total { align-items: flex-start; margin-left: 0; text-align: left; }
}
/* 400 以下两个日期框各占一行：半行放不下「开始日期（年-月-日）」这类空态标签（G5 N4：320 宽截掉 8px） */
@media (max-width: 399.98px) {
  .dmr-trades-toolbar .dmr-toolbar__row > .q-field.dmr-w-date { flex-basis: 100%; }
}
"""

"""策略页的样式片段（W2-G4）：当前策略主卡（身份与运行控制提示 + 事实格）、三张模型卡（宽 ≥ 1280 三列；768–1279 每张占满一行、
卡内左右两栏；手机单栏）、名单概况与口径说明。规则同主题 CSS：只用令牌，不写死颜色；不写 url( 与 content:；选择器都带 dmr- 类名。"""
from __future__ import annotations

CSS = """
/* Strategy page (W2-G4). KPI strip: four tiles stay on one row from 1024px up (three columns would orphan the fourth). */
.dmr-strategy-meta { display: flex; flex-wrap: wrap; align-items: baseline; gap: var(--dmr-space-2) var(--dmr-space-4);
  margin-top: calc(-1 * var(--dmr-space-2)); }
.dmr-strategy-scope { font-size: var(--dmr-fs-caption); line-height: 16px; color: var(--dmr-text-3); }
/* Current strategy: the model identity, description and run-control note beside a grid of facts (gate, run mode, ...). */
.dmr-strategy-current__grid { display: grid; grid-template-columns: minmax(0, 1fr); gap: var(--dmr-space-5); }
.dmr-strategy-current__identity { display: flex; flex-direction: column; gap: var(--dmr-space-3); min-width: 0; }
.dmr-strategy-current__title-row { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 12px; min-width: 0; }
.dmr-strategy-current__name { font-size: 20px; line-height: 28px; font-weight: 650; letter-spacing: -.2px; color: var(--dmr-text); overflow-wrap: anywhere; }
.dmr-strategy-current__desc { max-width: 760px; font-size: var(--dmr-fs-hint); line-height: 20px; color: var(--dmr-text-2); }
.dmr-strategy-current__facts { display: grid; grid-template-columns: repeat(auto-fill, minmax(148px, 1fr)); gap: var(--dmr-space-3); align-self: start; }
.dmr-strategy-fact { display: flex; flex-direction: column; gap: 2px; min-width: 0; padding: 10px 12px 10px 14px; color: var(--dmr-text);
  background: var(--dmr-surface-2); border: 1px solid var(--dmr-border); border-radius: var(--dmr-radius-m); box-shadow: inset 3px 0 0 var(--dmr-border-strong); }
.dmr-strategy-fact--ok { box-shadow: inset 3px 0 0 var(--dmr-tone-ok-bar); }
.dmr-strategy-fact--info, .dmr-strategy-fact--brand { box-shadow: inset 3px 0 0 var(--dmr-tone-info-bar); }
.dmr-strategy-fact--warn { background: var(--dmr-tone-warn-bg); box-shadow: inset 3px 0 0 var(--dmr-tone-warn-bar); }
.dmr-strategy-fact--danger { background: var(--dmr-tone-danger-bg); box-shadow: inset 4px 0 0 var(--dmr-tone-danger-bar); }
.dmr-strategy-fact--unknown { border-style: dashed; }
.dmr-strategy-fact__label { font-size: var(--dmr-fs-caption); line-height: 16px; color: var(--dmr-text-2); }
.dmr-strategy-fact__value { font-size: 15px; line-height: 22px; font-weight: 650; overflow-wrap: anywhere; font-variant-numeric: tabular-nums; }
.dmr-strategy-fact__sub { font-size: var(--dmr-fs-caption); line-height: 16px; color: var(--dmr-text-2); overflow-wrap: anywhere; }
.dmr-strategy-callout { display: flex; flex-wrap: wrap; align-items: flex-start; gap: 8px 10px; padding: 10px 12px; border: 1px solid var(--dmr-tone-info-bar);
  border-radius: var(--dmr-radius-m); background: var(--dmr-tone-info-bg); }
.dmr-strategy-callout__icon { margin-top: 1px; font-size: 18px; color: var(--dmr-tone-info-fg); }
.dmr-strategy-callout__text { display: flex; flex-direction: column; gap: 2px; flex: 1 1 220px; min-width: 0; }
.dmr-strategy-callout__title { font-size: var(--dmr-fs-caption); line-height: 16px; font-weight: 650; color: var(--dmr-tone-info-fg); }
.dmr-strategy-callout__body { font-size: var(--dmr-fs-hint); line-height: 20px; color: var(--dmr-text); }
.dmr-strategy-callout__link { align-self: center; white-space: nowrap; }
/* Model cards: description, performance strip (three stats), key parameters (name left, tabular value right). */
.dmr-strategy-models { display: grid; grid-template-columns: minmax(0, 1fr); gap: var(--dmr-space-4); align-items: stretch; }
.dmr-strategy-model__grid { display: grid; grid-template-columns: minmax(0, 1fr); gap: var(--dmr-space-4); }
.dmr-strategy-model__main, .dmr-strategy-model__params { display: flex; flex-direction: column; gap: var(--dmr-space-2); min-width: 0; }
.dmr-strategy-model__desc { font-size: var(--dmr-fs-hint); line-height: 20px; color: var(--dmr-text-2); }
.dmr-strategy-section-head { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px var(--dmr-space-3); }
.dmr-strategy-section-head > .dmr-more-link { margin-left: auto; }
.dmr-strategy-section-label { margin-top: var(--dmr-space-2); font-size: var(--dmr-fs-caption); line-height: 16px; font-weight: 650; letter-spacing: .4px;
  text-transform: uppercase; color: var(--dmr-text-2); }
.dmr-strategy-stats { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); background: var(--dmr-surface-2); border: 1px solid var(--dmr-border);
  border-radius: var(--dmr-radius-m); }
.dmr-strategy-stat { display: flex; flex-direction: column; gap: 2px; min-width: 0; padding: 8px 12px; color: var(--dmr-text); }
.dmr-strategy-stat + .dmr-strategy-stat { border-left: 1px solid var(--dmr-border); }
.dmr-strategy-stat__label { font-size: var(--dmr-fs-caption); line-height: 16px; color: var(--dmr-text-2); }
.dmr-strategy-stat__value { font-size: 17px; line-height: 24px; font-weight: 700; overflow-wrap: anywhere; }
.dmr-strategy-note { font-size: var(--dmr-fs-caption); line-height: 16px; color: var(--dmr-text-2); }
.dmr-strategy-params, .dmr-strategy-list { display: flex; flex-direction: column; min-width: 0; }
.dmr-strategy-kv { display: flex; align-items: baseline; gap: var(--dmr-space-4); min-width: 0; padding: 6px 0; border-bottom: 1px dashed var(--dmr-border); }
.dmr-strategy-kv:last-child { border-bottom: 0; }
.dmr-strategy-kv__label { flex: 0 1 auto; min-width: 0; font-size: var(--dmr-fs-hint); line-height: 18px; color: var(--dmr-text-2); }
.dmr-strategy-kv__value { flex: 0 0 auto; max-width: 55%; margin-left: auto; font-size: var(--dmr-fs-hint); line-height: 18px; font-weight: 600; text-align: right;
  color: var(--dmr-text); overflow-wrap: anywhere; }
.dmr-strategy-bottom { display: grid; grid-template-columns: minmax(0, 1fr); gap: var(--dmr-space-4); align-items: start; }
.dmr-strategy-notes { display: flex; flex-direction: column; gap: 6px; margin: 0; padding-left: 18px; font-size: var(--dmr-fs-hint); line-height: 20px;
  color: var(--dmr-text-2); }
@media (min-width: 768px) {
  .dmr-strategy-model__grid { grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); column-gap: var(--dmr-space-6); }
}
@media (min-width: 1024px) {
  .dmr-kpi-grid.dmr-strategy-kpis { grid-template-columns: repeat(4, minmax(0, 1fr)); }
  .dmr-strategy-current__grid { grid-template-columns: minmax(0, 1.1fr) minmax(0, 1fr); column-gap: var(--dmr-space-6); }
  .dmr-strategy-bottom { grid-template-columns: minmax(0, 1fr) minmax(0, 2fr); }
}
@media (min-width: 1280px) {
  .dmr-strategy-models { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .dmr-strategy-model__grid { grid-template-columns: minmax(0, 1fr); }
  .dmr-strategy-model__desc { min-height: 60px; }  /* three lines: the performance strips line up across the three cards */
}
"""

"""G5 样式片段：设置页（``pages/settings.py`` 的 v3 版式）。

宽屏（≥ 1024px）两栏：左侧固定的分组导航（P-14 工具带竖排：搜索框 + 锚点列表，随页面滚动停在视口内），右侧席位原因、
错误、无匹配提示与分组面板；DOM 顺序不变（原因、错误、工具带、无匹配、列表），只用网格定位。窄屏仍是列表上方的工具带。
分组面板里每项是一行（不再卡片套卡片），未保存的项保留警示左条并加浅底色。颜色一律用令牌。
"""
from __future__ import annotations

CSS = """
.dmr-set-layout { display: flex; flex-direction: column; gap: var(--dmr-space-4); width: 100%; min-width: 0; }
.dmr-set-layout > .dmr-reason:empty { display: none; }
/* The item list holds one panel per group (the theme's two-column item grid is for the v2 flat list). */
.nicegui-column.dmr-cfg-list.dmr-set-list { display: flex; flex-direction: column; gap: var(--dmr-space-4); }
.dmr-cfg-panel .dmr-panel__title.dmr-cfg-group-title { margin: 0; padding: 0; background: none; border: 0; font-size: 15px;
  line-height: 22px; font-weight: 650; scroll-margin-top: var(--dmr-space-4); }
.dmr-cfg-panel > .dmr-panel__body { display: flex; flex-direction: column; }
.dmr-cfg-panel .nicegui-column.dmr-cfg-item { border: 0; border-bottom: 1px solid var(--dmr-border); border-radius: 0; box-shadow: none;
  padding: 14px 16px; background: var(--dmr-surface); }
.dmr-cfg-panel .nicegui-column.dmr-cfg-item:last-child { border-bottom: 0; border-radius: 0 0 var(--dmr-radius-l) var(--dmr-radius-l); }
.dmr-cfg-panel .nicegui-column.dmr-cfg-item.dmr-cfg-item-unsaved { background: var(--dmr-tone-warn-bg);
  box-shadow: inset 3px 0 0 var(--dmr-warn-bar); }
.dmr-cfg-panel .dmr-cfg-m3 { padding: 14px 16px; border-bottom: 1px solid var(--dmr-border); background: var(--dmr-surface-2); }
.dmr-cfg-item .dmr-cfg-key { color: var(--dmr-text-3); }
.dmr-cfg-item .dmr-cfg-edit .q-field { min-width: 180px; max-width: 100%; }
/* Four item counts: one row from 768px up (the kit grid would wrap the fourth tile at 1024-1279). */
@media (min-width: 768px) { .dmr-kpi-grid.dmr-set-kpis { grid-template-columns: repeat(4, minmax(0, 1fr)); } }
@media (min-width: 1024px) {
  .dmr-set-layout { display: grid; grid-template-columns: 240px minmax(0, 1fr); column-gap: var(--dmr-space-5); row-gap: var(--dmr-space-4);
    align-items: start; }
  .dmr-set-layout > * { grid-column: 2; min-width: 0; }
  .dmr-set-layout > .dmr-cfg-tools { grid-column: 1; grid-row: 1 / span 8; position: sticky; top: 92px; align-self: start;
    flex-direction: column; flex-wrap: nowrap; align-items: stretch; gap: var(--dmr-space-4); padding: var(--dmr-space-4);
    max-height: calc(100vh - 116px); overflow-y: auto; }
  .dmr-set-layout > .dmr-cfg-tools .q-field.dmr-cfg-search { width: 100%; }
  .dmr-set-layout .dmr-cfg-nav { flex-direction: column; align-items: stretch; gap: var(--dmr-space-2); }
  .dmr-set-layout .dmr-cfg-nav-caption { font-size: var(--dmr-fs-caption); font-weight: 600; letter-spacing: .3px; color: var(--dmr-text-3);
    padding: 0 var(--dmr-space-2); }
  .dmr-set-layout .dmr-cfg-nav-links { flex-direction: column; flex-wrap: nowrap; gap: 2px; }
  .dmr-set-layout a.dmr-cfg-nav-link { display: block; white-space: normal; border: 0; border-left: 3px solid transparent;
    border-radius: 0 var(--dmr-radius-m) var(--dmr-radius-m) 0; padding: 7px 10px; font-size: var(--dmr-fs-body); line-height: 20px;
    color: var(--dmr-text-2); background: none; }
  .dmr-set-layout a.dmr-cfg-nav-link:hover { color: var(--dmr-text); background: var(--dmr-selected-bg); border-left-color: var(--dmr-selected-border);
    text-decoration: none; }
  .dmr-set-layout a.dmr-cfg-nav-link:focus-visible { outline: 2px solid var(--dmr-focus); outline-offset: 1px; }
}
"""

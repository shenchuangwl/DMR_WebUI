"""G5 样式片段：替身开发页（``pages/devpage.py`` 的 v3 版式）。

面板网格：宽屏（≥ 1280px）两列，「模拟手动下单」（绕过内核，警示色双线）与「最近的开发操作」占整行；窄屏一列。颜色一律用令牌。
"""
from __future__ import annotations

CSS = """
.dmr-standin-tag.dmr-dev-banner { align-self: flex-start; }
.nicegui-column.dmr-dev-grid.dmr-dev-panels { display: grid; grid-template-columns: minmax(0, 1fr); gap: var(--dmr-space-4); align-items: stretch; }
.dmr-dev-panels > .dmr-panel { grid-column: auto; height: 100%; }
.dmr-panel.dmr-card-bypass { border-left: 6px double var(--dmr-tone-warn-bar); }
.dmr-dev-panel > .dmr-panel__body { display: flex; flex-direction: column; align-items: flex-start; gap: var(--dmr-space-4); }
.dmr-dev-panel > .dmr-panel__body > .nicegui-row, .dmr-dev-panel > .dmr-panel__body > .dmr-dev-switches,
.dmr-dev-panel > .dmr-panel__body > .dmr-dev-log { align-self: stretch; }
/* Long card titles wrap next to their icon instead of dropping below it on narrow screens. */
.dmr-dev-panel .dmr-panel__heading { flex-wrap: nowrap; align-items: flex-start; }
.dmr-dev-panel .dmr-panel__heading > .dmr-panel__icon { align-self: flex-start; margin-top: 2px; }
.dmr-dev-fields.nicegui-row { gap: var(--dmr-space-3) var(--dmr-space-5); flex-wrap: wrap; align-items: flex-end; }
.dmr-dev-actions.nicegui-row { gap: var(--dmr-space-3); flex-wrap: wrap; align-items: center; }
.dmr-dev-choice { display: flex; flex-direction: column; gap: var(--dmr-space-2); }
.dmr-dev-chosen { font-size: var(--dmr-fs-body); line-height: 20px; font-weight: 600; color: var(--dmr-text); }
.dmr-dev-switches { display: grid; grid-template-columns: repeat(auto-fill, minmax(200px, 1fr)); gap: var(--dmr-space-2) var(--dmr-space-4); }
.dmr-dev-log { display: block; min-height: 40px; max-height: 320px; overflow-y: auto; padding: var(--dmr-space-3) var(--dmr-space-4);
  border: 1px solid var(--dmr-border); border-radius: var(--dmr-radius-m); background: var(--dmr-surface-2); color: var(--dmr-text-2);
  font-family: var(--dmr-font-mono); font-size: var(--dmr-fs-hint); line-height: 20px; }
.dmr-dev-log:empty { display: none; }
@media (min-width: 1280px) {
  .nicegui-column.dmr-dev-grid.dmr-dev-panels { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .dmr-dev-panels > .dmr-panel.dmr-card-bypass, .dmr-dev-panels > .dmr-panel.dmr-dev-log-panel { grid-column: 1 / -1; }
}
"""

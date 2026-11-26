"""操作日志页（W2-G3）的样式片段。分区跳转、表格面板与四格指标块的共用样式在 ``positions.py`` 片段里。"""
from __future__ import annotations

CSS = """
/* Panel header actions: the loaded-count text sits next to "load more"; the level filter wraps under the title on phones. */
.dmr-gridpanel .dmr-panel__actions > .dmr-hint { font-size: var(--dmr-fs-caption); line-height: 16px; color: var(--dmr-text-3); white-space: nowrap; }
.dmr-gridpanel .dmr-panel__actions > .dmr-seg { flex-wrap: wrap; }
/* Alerts-panel visibility probe (q-intersection): 1px, out of the flex flow, just below the panel header and the grid
   header, so "in view" means the header and the first alert rows are on screen. */
.dmr-panel.dmr-alerts-panel { position: relative; }
.dmr-alerts-panel .dmr-alerts-sentinel { position: absolute; top: 96px; left: 0; width: 1px; height: 1px; pointer-events: none; }
/* The "latest operation" KPI hint carries kernel codes (action, operator): monospace, may wrap anywhere. */
.dmr-kpi__hint.dmr-kernel-text { font-family: var(--dmr-font-mono); overflow-wrap: anywhere; }
"""

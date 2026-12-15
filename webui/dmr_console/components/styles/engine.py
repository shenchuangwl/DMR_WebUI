"""样式片段（P4，接口约定 §6.1、§6.2）：引擎模式（``DMR_ENV=engine``）才有的界面。每个选择器都带 ``dmr-eng-`` 开头的类名
（RC5，``tests/console/test_console_engine_default_unchanged.py`` 检查）；给元素加这些类的语句都在引擎分支里，所以缺省模式的
页面上没有元素会被这里的规则选中。只用 ``var(--dmr-*)`` 令牌。"""

CSS = """
/* ---- engine link lost / ledger unreadable: red frame on the status bar (shell adds dmr-eng-lost to dmr-statusbar) */
.dmr-statusbar.dmr-eng-lost { border: 2px solid var(--dmr-tone-danger-bar); border-radius: var(--dmr-radius-m); padding: 4px; }
/* one line at the top of the page body (shell): what the tables below are */
.dmr-eng-notice { padding: 8px 12px; border-left: 4px solid var(--dmr-tone-danger-bar); background: var(--dmr-tone-danger-bg);
  color: var(--dmr-tone-danger-fg); font-weight: 600; border-radius: var(--dmr-radius-m); }
/* stale data: same hatch and dashed outline as the kernel-lost style, keyed on the body class dmr-eng-stale */
.dmr-eng-stale .ag-row, .dmr-eng-stale .q-table tbody tr, .dmr-eng-stale .dmr-chart-surface {
  background-image: repeating-linear-gradient(135deg, var(--dmr-stale-hatch) 0 2px, transparent 2px 8px); }
.dmr-eng-stale .nicegui-aggrid, .dmr-eng-stale .q-table__container, .dmr-eng-stale .dmr-chart-surface {
  outline: 2px dashed var(--dmr-border-strong); outline-offset: 0; }

/* ---- engine pages: notes, key-value blocks, tables */
.dmr-eng-note { font-size: var(--dmr-fs-hint); line-height: 18px; color: var(--dmr-text-2); }
.dmr-eng-note.dmr-eng-note--warn { color: var(--dmr-warn-text); }
.dmr-eng-summary { font-size: var(--dmr-fs-hint); line-height: 20px; color: var(--dmr-text-2); font-variant-numeric: tabular-nums; }
.dmr-eng-blocks { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: var(--dmr-space-3); width: 100%; }
.dmr-eng-kv { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: var(--dmr-space-3); padding: 6px 0;
  border-bottom: 1px dashed var(--dmr-border); min-width: 0; }
.dmr-eng-kv:last-child { border-bottom: 0; }
.dmr-eng-kv__label { color: var(--dmr-text-2); font-size: var(--dmr-fs-hint); }
.dmr-eng-kv__value { text-align: right; overflow-wrap: anywhere; font-variant-numeric: tabular-nums; }
.dmr-eng-kv__value.dmr-eng-tone--ok { color: var(--dmr-tone-ok-fg); }
.dmr-eng-kv__value.dmr-eng-tone--warn { color: var(--dmr-warn-text); }
.dmr-eng-kv__value.dmr-eng-tone--danger { color: var(--dmr-danger-text); font-weight: 700; }
.dmr-eng-kv__value.dmr-eng-tone--unknown { color: var(--dmr-text-3); }
.dmr-eng-table { width: 100%; }
.dmr-eng-table .q-table tbody tr.dmr-eng-row-error td { background: var(--dmr-tone-danger-bg); }
/* dialog result line: succeeded but with engine warnings (warn tone, same box as the other three result looks) */
.dmr-msg.dmr-eng-result-warn:not(:empty) { align-self: stretch; box-sizing: border-box;
  padding: var(--dmr-space-2) var(--dmr-space-3) var(--dmr-space-2) 10px; border-radius: var(--dmr-radius-s);
  background: var(--dmr-tone-warn-bg); color: var(--dmr-tone-warn-fg); border-left: 4px solid var(--dmr-tone-warn-bar); }
.dmr-eng-warnings { margin: 4px 0 0 0; padding-left: 18px; color: var(--dmr-warn-text); font-size: var(--dmr-fs-hint); }

/* ---- settings: value differs from what the engine uses */
.dmr-eng-differs { border-left: 4px solid var(--dmr-tone-warn-bar); background: var(--dmr-tone-warn-bg); }
.dmr-eng-effective { font-size: var(--dmr-fs-hint); color: var(--dmr-text-2); }
.dmr-eng-differs .dmr-eng-effective { color: var(--dmr-warn-text); font-weight: 600; }
.dmr-eng-live-warning { color: var(--dmr-danger-text); font-weight: 600; font-size: var(--dmr-fs-hint); }
.dmr-eng-reauth { min-width: min(420px, calc(100vw - 32px)); gap: var(--dmr-space-2); }
"""

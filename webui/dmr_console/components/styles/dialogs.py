"""G5 样式片段：统一操作弹窗（``components/opdialogs.py`` 的 v3 框架）。

结构：卡片 ``.dmr-dlg``（仍带 ``dmr-dialog`` / ``dmr-dialog-wide``）= 标题栏 ``.dmr-dlg__head``（语气图标、标题、副标题）+
正文 ``.dmr-dlg__body``（内容多时只滚正文）+ 底部按钮区 ``.dmr-dlg__foot``（DOM 顺序即视觉与 Tab 顺序）。
宽度随内容：560px，一键全平与切换 760px，都不超过 94vw；手机（< 768px）全宽、贴底。颜色一律用令牌。
"""
from __future__ import annotations

CSS = """
/* Card: header / scrolling body / footer; the card itself never scrolls, so the title and the buttons stay in view. */
.q-card.dmr-dlg.dmr-dialog { display: flex; flex-direction: column; align-items: stretch; gap: 0; padding: 0; overflow: hidden;
  width: min(560px, 94vw); min-width: 0; max-width: 94vw; max-height: calc(100vh - 48px); border-radius: 12px;
  border: 1px solid var(--dmr-border); }
.q-card.dmr-dlg.dmr-dialog.dmr-dialog-wide { width: min(760px, 94vw); }
.q-dialog__inner > .q-card.dmr-dlg { max-height: calc(100vh - 48px); }
.dmr-dlg__head { display: flex; align-items: flex-start; gap: var(--dmr-space-4); padding: 16px 20px 14px;
  border-bottom: 1px solid var(--dmr-border); background: var(--dmr-surface); box-shadow: inset 0 3px 0 var(--dmr-brand); }
.dmr-dlg__head--warn { box-shadow: inset 0 3px 0 var(--dmr-tone-warn-bar); }
.dmr-dlg__head--danger { box-shadow: inset 0 3px 0 var(--dmr-tone-danger-bar); }
.dmr-dlg__head--info { box-shadow: inset 0 3px 0 var(--dmr-tone-info-bar); }
.dmr-dlg__icon { flex: 0 0 auto; width: 36px; height: 36px; font-size: 20px; border-radius: var(--dmr-radius-l);
  color: var(--dmr-brand-text); background: var(--dmr-brand-soft); border: 1px solid var(--dmr-brand-border); }
.dmr-dlg__icon--warn { color: var(--dmr-tone-warn-fg); background: var(--dmr-tone-warn-bg); border-color: var(--dmr-tone-warn-bar); }
.dmr-dlg__icon--danger { color: var(--dmr-tone-danger-fg); background: var(--dmr-tone-danger-bg); border-color: var(--dmr-tone-danger-bar); }
.dmr-dlg__icon--info { color: var(--dmr-tone-info-fg); background: var(--dmr-tone-info-bg); border-color: var(--dmr-tone-info-bar); }
.dmr-dlg__titles { display: flex; flex-direction: column; gap: 2px; min-width: 0; flex: 1 1 auto; }
.dmr-h2.dmr-dlg__title { margin: 0; font-size: 17px; line-height: 24px; font-weight: 650; color: var(--dmr-text); overflow-wrap: anywhere; }
.dmr-hint.dmr-dlg__sub { font-size: var(--dmr-fs-hint); line-height: 19px; color: var(--dmr-text-2); overflow-wrap: anywhere; }
.dmr-dlg__body { display: flex; flex-direction: column; gap: var(--dmr-space-4); flex: 1 1 auto; min-height: 0; overflow-y: auto;
  padding: 16px 20px; background: var(--dmr-surface); }
.dmr-dlg__foot { display: flex; flex-wrap: wrap; align-items: center; gap: var(--dmr-space-3); padding: 12px 20px;
  border-top: 1px solid var(--dmr-border); background: var(--dmr-surface-2); }
.dmr-dlg__foot-group { display: contents; }
.dmr-dlg__foot .q-btn { min-height: 36px; }
/* Body pieces */
.q-field.dmr-dlg-field { width: 100%; }
.q-field.dmr-dlg-field .q-field__label { max-width: none; overflow: visible; }
.dmr-dlg-choices.nicegui-row { gap: var(--dmr-space-3); flex-wrap: wrap; }
.dmr-dlg-inline.nicegui-row { gap: var(--dmr-space-3); flex-wrap: nowrap; align-items: flex-end; }
.q-field.dmr-dlg-custom { flex: 1 1 220px; max-width: 260px; min-width: 0; }
.dmr-dlg-picklist { display: flex; flex-direction: column; gap: var(--dmr-space-3); }
.dmr-dlg-preview { display: flex; flex-direction: column; gap: var(--dmr-space-3); }
.dmr-preview.dmr-dlg-preview__title { margin: var(--dmr-space-2) 0 0; padding: 0; background: none; border: 0; border-radius: 0;
  font-size: var(--dmr-fs-hint); line-height: 18px; font-weight: 650; color: var(--dmr-text); white-space: normal; }
.dmr-preview.dmr-dlg-preview__title.dmr-hint { color: var(--dmr-text-2); }
.dmr-preview.dmr-dlg-preview__title.dmr-warn-text { color: var(--dmr-warn-text); }
.dmr-preview.dmr-dlg-preview__title:first-child { margin-top: 0; }
.q-table__container.dmr-dlg-table { background: var(--dmr-surface); color: var(--dmr-text); border-color: var(--dmr-border);
  border-radius: var(--dmr-radius-m); box-shadow: none; }
.dmr-dlg-table .q-table__middle { max-height: 232px; }
.dmr-dlg-table .q-table th { position: sticky; top: 0; z-index: 1; font-size: var(--dmr-fs-caption); font-weight: 600;
  color: var(--dmr-text-2); background: var(--dmr-surface-2); }
.dmr-dlg-table .q-table td { font-size: var(--dmr-fs-hint); color: var(--dmr-text); }
.dmr-dlg-table .q-table th, .dmr-dlg-table .q-table td { border-color: var(--dmr-border); }
.dmr-dlg-table .q-table td.dmr-num, .dmr-dlg-table .q-table th.dmr-num { font-family: var(--dmr-font-mono); font-variant-numeric: tabular-nums;
  text-align: right; white-space: nowrap; }
.dmr-dlg-table .q-table td.dmr-dlg-nowrap { white-space: nowrap; }
.dmr-dlg-table .q-table__bottom { min-height: 36px; font-size: var(--dmr-fs-hint); color: var(--dmr-text-2); border-color: var(--dmr-border); }
.dmr-dlg-stage.nicegui-column { gap: var(--dmr-space-4); }
.dmr-dlg-stage:empty { display: none; }
.dmr-dl.dmr-dlg-summary { padding: 2px 12px; background: var(--dmr-surface-2); border: 1px solid var(--dmr-border); border-radius: var(--dmr-radius-m); }
.dmr-dlg-summary .dmr-dl__item:last-child { border-bottom: 0; }
.dmr-dlg-summary .dmr-dl__term { max-width: 45%; }
.dmr-hint.dmr-dlg-notes { padding: 2px 0 2px 10px; border-left: 3px solid var(--dmr-tone-info-bar); color: var(--dmr-text-2); }
.dmr-dlg .q-checkbox, .dmr-dlg .q-radio { color: var(--dmr-text); }
@media (max-width: 767.98px) {
  .q-dialog__inner--minimized:has(> .dmr-dlg) { padding: 0; align-items: flex-end; }
  .q-card.dmr-dlg.dmr-dialog, .q-card.dmr-dlg.dmr-dialog.dmr-dialog-wide { width: 100%; max-width: 100%; padding: 0;
    max-height: calc(100vh - 24px); border-radius: 14px 14px 0 0; border-bottom: 0; }
  .q-dialog__inner > .q-card.dmr-dlg { max-height: calc(100vh - 24px); }
  .dmr-dlg__head { padding: 14px 16px 12px; gap: var(--dmr-space-3); }
  .dmr-dlg__body { padding: 14px 16px; }
  .dmr-dlg__foot { padding: 10px 16px 14px; }
  .dmr-dlg__foot .q-btn { flex: 1 1 auto; }
  .dmr-dlg-inline.nicegui-row { flex-wrap: wrap; }
  .q-field.dmr-dlg-custom { max-width: none; }
}
"""

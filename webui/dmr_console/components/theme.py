"""样式（v3 设计系统「精密终端」）：常量字符串，页面构建时放进 <head>（不含任何内核数据）。

- 令牌：沿用 ``--dmr-*`` 命名，只增不删；浅色（``:root, body.body--light``）与深色（``body.body--dark``）各一套取值。
  中性石板色面板（bg / surface / surface-2 / surface-3），单一靛蓝品牌色（brand / on-brand / brand-text），语义色
  （ok / info / warn / danger / unknown 的 fg / bg / bar），涨跌色（up / down 及 -bg），图表配色 chart-1..6，阴影
  elev-1..2，字号阶 12 / 13 / 14 / 16 / 20 / 24 / 30，4px 间距网格，卡片圆角 10px，1px 描边。
- 涨跌色习惯：``body`` 上有 ``dmr-updown-cn`` 时 ``--dmr-up / --dmr-down``（及 -bg）互换为红涨绿跌；画布（ECharts）不认
  CSS 变量，用 ``updown_colors`` 取同一组颜色。
- 字体只用本机字体栈（Roboto 随 NiceGUI 本地提供），带中文回退；数字一律 ``tabular-nums``。
- 结构规则：不写 ``url(``、不写生成内容；断点只在这一处（1024 / 1280 / 1440，另有 768 手机与 900 登录页）。
"""
from __future__ import annotations

TONES = ("ok", "info", "warn", "danger", "unknown")

# P-93 图标：连字名全部来自 NiceGUI 随包的 Material Icons 本地字体（static/fonts.css），不从网络取。Quasar 渲染的 q-icon
# 一律带 aria-hidden="true"，图标不进可访问名称：按钮、链接、横幅的名字仍是原文字。状态卡、横幅、结果区的图标元素在 DOM 里
# 排在原有文字之后（页面文字仍是「标签\n值」的结构），视觉上由下面 CSS 放到文字前面。
TONE_ICONS = {"ok": "check_circle", "info": "info", "warn": "warning", "danger": "report", "unknown": "help"}
BANNER_ICONS = {"standin": "warning", "live": "report", "lost": "sync_problem"}
RESULT_ICONS = {"dmr-result-ok": "check_circle", "dmr-result-refused": "report", "dmr-result-unknown": "help"}
# 按钮图标只给「主要」与「危险」两级里方案 §6.5.2 末列列出的按钮：总览五个操作按「操作键」取，危险确认一律 warning
OPERATION_ICONS = {"start": "play_arrow", "stop": "stop", "partial_close": "remove_circle_outline", "close_all": "warning",
                   "switch": "swap_horiz"}
DANGER_ICON = "warning"
UPDOWN_CLASS = "dmr-updown-cn"  # body 上有它 = 红涨绿跌（--dmr-up / --dmr-down 互换）

# 涨跌色（画布用，与 CSS 令牌同值）：(习惯, 是否深色) → (涨, 跌)。K 线蜡烛等 ECharts 系列按这里取色，随习惯与明暗重建。
_GREEN = {False: "#056a3c", True: "#4ade80"}
_RED = {False: "#b42318", True: "#fd8a80"}
# 图表系列配色（--dmr-chart-1..6）：靛蓝、青、橙、品红、蓝、灰；浅色与深色各一套，相邻两色在灰度下也能区分。
CHART_PALETTE = {False: ("#4f46e5", "#0e9384", "#dc6803", "#c11574", "#1570ef", "#667085"),
                 True: ("#8b8ef8", "#2ed3b7", "#fdb022", "#f670c7", "#53b1fd", "#98a2b3")}


def updown_colors(updown: str, dark: bool | None) -> tuple[str, str]:
    """(涨色, 跌色)：``updown`` 为 ``"cn"`` 时红涨绿跌，其余绿涨红跌；``dark`` 只有显式 True 才取深色值（跟随系统时服务端
    不知道明暗，画布按浅色底板画，与 K 线的白底板一致）。"""
    dark_ = dark is True
    green, red = _GREEN[dark_], _RED[dark_]
    return (red, green) if updown == "cn" else (green, red)


def chart_palette(dark: bool | None) -> list[str]:
    """ECharts 系列配色（``color`` 数组），与 ``--dmr-chart-1..6`` 同值。"""
    return list(CHART_PALETTE[dark is True])


# P-10 K 线深色主题：ECharts 主题字典，只含背景、文字、轴线与提示框的颜色（裁定 12①）。画布不认 CSS 变量，所以取值照抄深色令牌：
# 文字 --dmr-text #e7ebf1，轴标签 --dmr-text-2 #a9b3c1，轴线 --dmr-border-strong #6e7c90，分隔线 --dmr-border #2a3441，
# 提示框 --dmr-surface-2 #19202a。背景透明：底色由容器（.dmr-chart-themed → --dmr-surface #121821）给，失联斜纹照样透出。
# 只在操作员显式选了「深色」时传入；系列颜色（蜡烛、DMR 线、标记、止损线）不在这里（P-09/P-94）。
ECHART_DARK_THEME = {
    "backgroundColor": "transparent",
    "textStyle": {"color": "#e7ebf1"},
    "legend": {"textStyle": {"color": "#e7ebf1"}, "inactiveColor": "#667085"},
    "categoryAxis": {"axisLine": {"lineStyle": {"color": "#6e7c90"}}, "axisTick": {"lineStyle": {"color": "#6e7c90"}},
                     "axisLabel": {"color": "#a9b3c1"}, "splitLine": {"lineStyle": {"color": ["#2a3441"]}},
                     "nameTextStyle": {"color": "#a9b3c1"}},
    "valueAxis": {"axisLine": {"lineStyle": {"color": "#6e7c90"}}, "axisTick": {"lineStyle": {"color": "#6e7c90"}},
                  "axisLabel": {"color": "#a9b3c1"}, "splitLine": {"lineStyle": {"color": ["#2a3441"]}},
                  "nameTextStyle": {"color": "#a9b3c1"}},
    "tooltip": {"backgroundColor": "#19202a", "borderColor": "#6e7c90", "textStyle": {"color": "#e7ebf1"}},
    "axisPointer": {"lineStyle": {"color": "#a9b3c1"}, "crossStyle": {"color": "#a9b3c1"},
                    "label": {"backgroundColor": "#e7ebf1", "color": "#121821"}},
}

CSS = """
/* Layering: palette values live only in the token blocks below; component classes reference --dmr-* tokens. */
:root, body.body--light {
  --dmr-font: "Roboto", -apple-system, BlinkMacSystemFont, "Segoe UI", "Helvetica Neue", Arial, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Noto Sans CJK SC", "Source Han Sans SC", "WenQuanYi Micro Hei", sans-serif;
  --dmr-font-mono: "JetBrains Mono", "SFMono-Regular", ui-monospace, Menlo, Consolas, "Liberation Mono", "Noto Sans Mono CJK SC", monospace;
  --dmr-fs-caption: 12px; --dmr-fs-hint: 13px; --dmr-fs-body: 14px; --dmr-fs-section: 16px; --dmr-fs-page-title: 20px; --dmr-fs-kpi: 24px; --dmr-fs-display: 30px;
  --dmr-space-1: 2px; --dmr-space-2: 4px; --dmr-space-3: 8px; --dmr-space-4: 12px; --dmr-space-5: 16px; --dmr-space-6: 24px; --dmr-space-7: 32px;
  --dmr-radius-s: 4px; --dmr-radius-m: 6px; --dmr-radius-l: 10px; --dmr-radius-pill: 999px;
  --dmr-bg: #f4f6f9; --dmr-surface: #ffffff; --dmr-surface-2: #f2f4f7; --dmr-surface-3: #e8ecf1;
  --dmr-border: #dde3ea; --dmr-border-strong: #788396;
  --dmr-text: #101828; --dmr-text-2: #475467; --dmr-text-3: #5f6b7d; --dmr-text-disabled: #98a2b3;
  --dmr-brand: #4f46e5; --dmr-on-brand: #ffffff; --dmr-brand-text: #4338ca; --dmr-brand-soft: #eef2ff; --dmr-brand-border: #c7d2fe;
  --dmr-focus: #4f46e5; --dmr-selected-bg: #eef2ff; --dmr-selected-border: #4f46e5;
  --dmr-header-bg: #ffffff; --dmr-header-text: #101828; --dmr-header-text-2: #475467; --dmr-header-text-3: #5f6b7d;
  --dmr-header-hover-bg: #f2f4f7; --dmr-header-active-bg: #eef2ff; --dmr-header-focus: #4f46e5; --dmr-header-border: #e4e7ec;
  --dmr-banner-standin-a: #fef0c7; --dmr-banner-standin-b: #fedf89; --dmr-banner-standin-text: #7a2e0e; --dmr-banner-standin-edge: #dc6803;
  --dmr-banner-danger-bg: #b42318; --dmr-banner-danger-text: #ffffff; --dmr-banner-danger-edge: #7a271a; --dmr-banner-lost-stripe: #912018;
  --dmr-chart-surface: #ffffff;
  --dmr-action: #4f46e5; --dmr-on-action: #ffffff; --dmr-action-text: #4338ca;
  --dmr-danger: #c42b1c; --dmr-on-danger: #ffffff; --dmr-danger-edge: #7a271a; --dmr-danger-text: #b42318;
  --dmr-warn-text: #a1440b; --dmr-warn-bar: #c4640a;
  --dmr-tone-ok-bg: #ecfdf3; --dmr-tone-ok-bar: #079455; --dmr-tone-ok-fg: #05603a;
  --dmr-tone-info-bg: #eff8ff; --dmr-tone-info-bar: #1570ef; --dmr-tone-info-fg: #1849a9;
  --dmr-tone-warn-bg: #fffaeb; --dmr-tone-warn-bar: #c4640a; --dmr-tone-warn-fg: #93370d;
  --dmr-tone-danger-bg: #fef3f2; --dmr-tone-danger-bar: #d92d20; --dmr-tone-danger-fg: #b42318;
  --dmr-tone-unknown-bg: #f2f4f7; --dmr-tone-unknown-bar: #667085; --dmr-tone-unknown-fg: #344054;
  --dmr-green: #056a3c; --dmr-red: #b42318;
  --dmr-up: #056a3c; --dmr-down: #b42318; --dmr-flat: #475467; --dmr-up-bg: #ecfdf3; --dmr-down-bg: #fef3f2;
  --dmr-row-danger-bg: rgba(217,45,32,.08); --dmr-row-warn-bg: rgba(247,144,9,.12);
  --dmr-row-danger-bar: #d92d20; --dmr-row-warn-bar: #c4640a; --dmr-row-hover-bg: rgba(16,24,40,.04);
  --dmr-stale-hatch: rgba(16,24,40,.06);
  --dmr-inverse-bg: #101828; --dmr-inverse-text: #ffffff;
  --dmr-scrim: rgba(16,24,40,.48);
  --dmr-chart-1: #4f46e5; --dmr-chart-2: #0e9384; --dmr-chart-3: #dc6803; --dmr-chart-4: #c11574; --dmr-chart-5: #1570ef; --dmr-chart-6: #667085;
  --dmr-elev-1: 0 1px 2px rgba(16,24,40,.05); --dmr-elev-2: 0 12px 28px -8px rgba(16,24,40,.22), 0 2px 6px rgba(16,24,40,.06);
}
body.body--dark {
  --dmr-bg: #0b1016; --dmr-surface: #121821; --dmr-surface-2: #19202a; --dmr-surface-3: #222a36;
  --dmr-border: #2a3441; --dmr-border-strong: #6e7c90;
  --dmr-text: #e7ebf1; --dmr-text-2: #a9b3c1; --dmr-text-3: #8f9aab; --dmr-text-disabled: #667085;
  --dmr-brand: #5b5bd6; --dmr-on-brand: #ffffff; --dmr-brand-text: #a5b4fc; --dmr-brand-soft: #1e2142; --dmr-brand-border: #3f4396;
  --dmr-focus: #a5b4fc; --dmr-selected-bg: #1e2142; --dmr-selected-border: #a5b4fc;
  --dmr-header-bg: #0e131a; --dmr-header-text: #e7ebf1; --dmr-header-text-2: #a9b3c1; --dmr-header-text-3: #8f9aab;
  --dmr-header-hover-bg: #19202a; --dmr-header-active-bg: #1e2142; --dmr-header-focus: #a5b4fc; --dmr-header-border: #222a35;
  --dmr-banner-standin-a: #3a2a07; --dmr-banner-standin-b: #4a370b; --dmr-banner-standin-text: #fedf89; --dmr-banner-standin-edge: #f5a524;
  --dmr-banner-danger-bg: #b42318; --dmr-banner-danger-text: #ffffff; --dmr-banner-danger-edge: #fda29b; --dmr-banner-lost-stripe: #912018;
  --dmr-action: #5b5bd6; --dmr-on-action: #ffffff; --dmr-action-text: #a5b4fc;
  --dmr-danger: #c42b1c; --dmr-on-danger: #ffffff; --dmr-danger-edge: #fda29b; --dmr-danger-text: #fda29b;
  --dmr-warn-text: #fec84b; --dmr-warn-bar: #f5a524;
  --dmr-tone-ok-bg: #0e2a1f; --dmr-tone-ok-bar: #32d583; --dmr-tone-ok-fg: #75e0a7;
  --dmr-tone-info-bg: #0c2340; --dmr-tone-info-bar: #53b1fd; --dmr-tone-info-fg: #84caff;
  --dmr-tone-warn-bg: #2d2207; --dmr-tone-warn-bar: #f5a524; --dmr-tone-warn-fg: #fec84b;
  --dmr-tone-danger-bg: #3a1517; --dmr-tone-danger-bar: #f97066; --dmr-tone-danger-fg: #fda29b;
  --dmr-tone-unknown-bg: #1f2733; --dmr-tone-unknown-bar: #8a95a6; --dmr-tone-unknown-fg: #b9c1cd;
  --dmr-green: #4ade80; --dmr-red: #fd8a80;
  --dmr-up: #4ade80; --dmr-down: #fd8a80; --dmr-flat: #a9b3c1; --dmr-up-bg: #0e2a1f; --dmr-down-bg: #3a1517;
  --dmr-row-danger-bg: rgba(249,112,102,.13); --dmr-row-warn-bg: rgba(245,165,36,.14);
  --dmr-row-danger-bar: #f97066; --dmr-row-warn-bar: #f5a524; --dmr-row-hover-bg: rgba(231,235,241,.05);
  --dmr-stale-hatch: rgba(231,235,241,.07);
  --dmr-inverse-bg: #e7ebf1; --dmr-inverse-text: #101828;
  --dmr-scrim: rgba(0,0,0,.6);
  --dmr-chart-1: #8b8ef8; --dmr-chart-2: #2ed3b7; --dmr-chart-3: #fdb022; --dmr-chart-4: #f670c7; --dmr-chart-5: #53b1fd; --dmr-chart-6: #98a2b3;
  --dmr-elev-1: 0 1px 2px rgba(0,0,0,.4); --dmr-elev-2: 0 16px 36px -10px rgba(0,0,0,.7), 0 2px 8px rgba(0,0,0,.4);
}
/* Layout tokens live on :root only (body never redeclares them), so the breakpoint blocks can change them. */
:root { --dmr-topbar-h: 56px; --dmr-sidebar-w: 232px; --dmr-rail-w: 64px; --dmr-gutter: 24px; }
/* Up/down habit: red up, green down (Chinese mainland convention) when body carries dmr-updown-cn; the default is green up. */
body.body--light.dmr-updown-cn { --dmr-up: #b42318; --dmr-down: #056a3c; --dmr-up-bg: #fef3f2; --dmr-down-bg: #ecfdf3; }
body.body--dark.dmr-updown-cn { --dmr-up: #fd8a80; --dmr-down: #4ade80; --dmr-up-bg: #3a1517; --dmr-down-bg: #0e2a1f; }
/* Quasar brand colors: NiceGUI writes --q-* as plain inline styles on body; author !important wins over them. */
body, body.body--light { --q-primary: #4f46e5 !important; --q-negative: #c42b1c !important; --q-positive: #079455 !important; }
body.body--dark { --q-primary: #a5b4fc !important; --q-negative: #f97066 !important; --q-positive: #32d583 !important; --q-dark: #121821 !important; --q-dark-page: #0b1016 !important; }
/* Solid buttons still on Quasar brand classes keep white text >= 4.5:1 in dark (inputs keep the brighter --q-primary). */
body.body--dark .q-btn.bg-primary { --q-primary: var(--dmr-action); }
body.body--dark .q-btn.bg-negative { --q-negative: var(--dmr-danger); }
body { background: var(--dmr-bg); color: var(--dmr-text); font-family: var(--dmr-font); font-size: var(--dmr-fs-body); -webkit-font-smoothing: antialiased; }
.nicegui-content { padding: 0; }
.dmr-num { font-variant-numeric: tabular-nums; }
.dmr-sr-only { position: absolute !important; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; border: 0; }

/* ===================================================================== shell: header and top bar
   The fixed Quasar header holds the 56px top bar, the full-width lost banner, and (absolutely positioned right under the
   header, whatever its height) the sidebar nav and the drawer scrim. The page container already pads itself by the header
   height, so nothing overlaps. */
.dmr-header { background: var(--dmr-header-bg); color: var(--dmr-header-text); padding: 0; gap: 0; border-bottom: 1px solid var(--dmr-header-border); }
/* Environment accent: a 3px line along the top edge of the header, amber for the stand-in, red for live. */
.dmr-header:has(.dmr-env .dmr-banner-standin) { box-shadow: inset 0 3px 0 var(--dmr-banner-standin-edge); }
.dmr-header:has(.dmr-env .dmr-banner-live) { box-shadow: inset 0 3px 0 var(--dmr-danger); }
.dmr-topbar { display: flex; align-items: center; flex-wrap: nowrap; gap: var(--dmr-space-3); width: 100%; min-height: var(--dmr-topbar-h); padding: 3px 16px 0; }
.dmr-topbar-spacer { flex: 1 1 auto; min-width: var(--dmr-space-3); }
.dmr-topbar-tools { display: flex; align-items: center; gap: var(--dmr-space-3); flex: 0 0 auto; }
.dmr-brand { display: flex; align-items: center; gap: 10px; flex: 0 0 auto; margin-right: var(--dmr-space-2); }
.dmr-brand-mark { display: inline-grid; place-items: center; width: 30px; height: 30px; border-radius: 8px; flex: 0 0 auto;
  background: linear-gradient(140deg, #6366f1 0%, #4338ca 100%); color: #ffffff; box-shadow: inset 0 0 0 1px rgba(255,255,255,.14), 0 1px 2px rgba(16,24,40,.2); }
.dmr-brand-mark__icon { font-size: 19px; }
.dmr-title { font-size: 15px; line-height: 20px; font-weight: 700; letter-spacing: .2px; color: var(--dmr-header-text); white-space: nowrap; }
/* Environment badge: the stand-in / live banner elements of v2 (same text and marks), drawn as a pill in the top bar. */
.dmr-env { display: flex; align-items: center; gap: var(--dmr-space-2); flex: 0 1 auto; min-width: 0; }
.dmr-env:empty { display: none; }
.dmr-env .dmr-banner { width: auto; max-width: 280px; padding: 3px 10px 3px 7px; border-radius: var(--dmr-radius-pill); border: 1px solid; }
.dmr-env .nicegui-column.dmr-banner { display: inline-grid; grid-template-columns: auto minmax(0, 1fr); column-gap: 5px; align-items: center; }
.dmr-env .dmr-banner > .dmr-banner-text { grid-column: 2; grid-row: 1; font-size: var(--dmr-fs-caption); line-height: 16px; font-weight: 700; letter-spacing: .2px; }
.dmr-env .dmr-banner > .dmr-banner-detail { grid-column: 2; grid-row: 2; font-size: 11px; line-height: 14px; }
.dmr-env .dmr-banner > .dmr-banner-icon { grid-column: 1; grid-row: 1; font-size: 15px; }
.dmr-env .dmr-banner-warn { background: var(--dmr-banner-standin-a); color: var(--dmr-banner-standin-text); border-color: var(--dmr-banner-standin-edge); }
.dmr-env .dmr-banner-danger { background: var(--dmr-banner-danger-bg); color: var(--dmr-banner-danger-text); border-color: var(--dmr-banner-danger-edge); }
.dmr-link { flex: 0 0 auto; padding: 0 var(--dmr-space-2); }
.dmr-topbar .dmr-link .dmr-dot__label { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
/* Account summary: equity and available margin as two small stacked figures. */
.dmr-acct { display: flex; align-items: center; gap: 14px; height: 34px; padding: 0 var(--dmr-space-4); margin-left: var(--dmr-space-2);
  border-left: 1px solid var(--dmr-header-border); flex: 0 0 auto; }
.dmr-acct__item { display: flex; flex-direction: column; gap: 1px; }
.dmr-acct__label { font-size: var(--dmr-fs-caption); line-height: 14px; color: var(--dmr-header-text-3); white-space: nowrap; }
.dmr-acct__value { font-size: var(--dmr-fs-hint); line-height: 17px; font-weight: 600; color: var(--dmr-header-text); white-space: nowrap; }
.dmr-acct__unit { margin-left: 3px; font-size: 11px; font-weight: 500; color: var(--dmr-header-text-3); }
.dmr-acct.dmr-acct--stale .dmr-acct__value { color: var(--dmr-header-text-2); text-decoration: underline dashed var(--dmr-warn-bar); text-underline-offset: 3px; }
.dmr-seat-pill { flex: 0 1 auto; max-width: 200px; min-width: 0; }
/* Alert bell: an icon link with an unread counter; the counter's colour follows the worst new alert level. */
.dmr-bell { position: relative; display: inline-grid; place-items: center; width: 36px; height: 36px; flex: 0 0 auto; border-radius: 8px;
  color: var(--dmr-header-text-2) !important; text-decoration: none; }
.dmr-bell:hover { background: var(--dmr-header-hover-bg); color: var(--dmr-header-text) !important; opacity: 1; }
.dmr-bell__icon { font-size: 22px; }
.dmr-bell.dmr-bell--new .dmr-bell__icon { color: var(--dmr-header-text); }
.dmr-bell__count { position: absolute; top: 2px; right: 0; min-width: 18px; height: 18px; padding: 0 5px; border-radius: var(--dmr-radius-pill);
  font-size: 11px; line-height: 18px; font-weight: 700; text-align: center; font-variant-numeric: tabular-nums;
  color: #ffffff; background: var(--dmr-brand); box-shadow: 0 0 0 2px var(--dmr-header-bg); }
.dmr-bell__count.dmr-bell__count--danger { background: var(--dmr-danger); color: #ffffff; }
.dmr-bell__count.dmr-bell__count--warn { background: #f79009; color: #101828; }
.dmr-tz { display: inline-flex; align-items: center; gap: 4px; flex: 0 0 auto; font-size: var(--dmr-fs-caption); color: var(--dmr-header-text-2); white-space: nowrap; }
.dmr-tz__icon { font-size: 16px; color: var(--dmr-header-text-3); }
.dmr-operator { color: var(--dmr-header-text-2); font-size: var(--dmr-fs-hint); white-space: nowrap; padding-left: var(--dmr-space-4);
  border-left: 1px solid var(--dmr-header-border); }
.q-btn.dmr-logout { font-size: var(--dmr-fs-hint); padding: 0 8px; min-height: 32px; border-radius: var(--dmr-radius-m); }
.q-btn.dmr-logout .q-icon.on-left { font-size: 18px; margin-right: 4px; }
/* Segmented controls (language, up/down colours, theme; also kit.segmented): a quiet track with the current option raised.
   The current option (WCAG 1.4.11, both themes, not below v2's 4.47:1): a 2px --dmr-selected-border bar along its bottom edge
   (light 5.7:1+, dark 7:1+ against the option and the track) and a 1px --dmr-border-strong frame (>= 3:1 against the track).
   Both are inset/outer box-shadows kept in --dmr-btn-cue, so the focus rings below keep them; forced colours: 2px bottom border. */
.dmr-seg { display: inline-flex; align-items: center; gap: 2px; padding: 2px; flex: 0 0 auto; border-radius: 8px; background: var(--dmr-surface-2);
  border: 1px solid var(--dmr-border); }
.dmr-seg .q-btn.dmr-seg-btn { min-height: 26px; padding: 0 8px; border-radius: 6px; font-size: var(--dmr-fs-caption); font-weight: 500; line-height: 16px; }
.dmr-seg .q-btn.dmr-seg-btn .q-icon { font-size: 16px; }
.dmr-seg .q-btn.dmr-seg-btn .q-icon.on-left { margin-right: 4px; }
.dmr-seg .q-btn.dmr-seg-current { background: var(--dmr-surface); color: var(--dmr-text); font-weight: 600;
  --dmr-btn-cue: inset 0 -2px 0 var(--dmr-selected-border), 0 0 0 1px var(--dmr-border-strong); box-shadow: var(--dmr-btn-cue); }
body.body--dark .dmr-seg .q-btn.dmr-seg-current { background: var(--dmr-surface-3); }
/* Up/down buttons: two small triangles stacked in the habit's own colours (fixed, they show what each choice means). */
.dmr-updown-switch .q-btn.dmr-seg-btn .q-btn__content { display: grid; grid-template-columns: auto; place-items: center; }
.dmr-updown-switch .q-btn.dmr-seg-btn .q-icon.dmr-ud { font-size: 22px; height: 9px; line-height: 9px; overflow: visible; display: grid; place-items: center; }
.dmr-ud.dmr-ud--green { color: var(--dmr-green); }
.dmr-ud.dmr-ud--red { color: var(--dmr-red); }
.dmr-updown-switch .q-btn.dmr-seg-btn .q-btn__content > .block,
.dmr-locale-switch .q-btn.dmr-seg-btn .q-btn__content > .block { white-space: nowrap; }
.dmr-updown-switch .q-btn.dmr-seg-btn .q-btn__content > .block { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
/* Theme buttons show icons only on the top bar (text only visually hidden; the media blocks below). */
.dmr-theme-switch { flex: 0 0 auto; }

/* ===================================================================== shell: sidebar navigation
   One <nav> element at every width: expanded 232px from 1280 up, a 64px icon rail at 1024-1279, a drawer below 1024. */
.q-btn.dmr-nav-toggle { display: none; }
.dmr-navbar { display: flex; flex-direction: column; gap: 14px; position: absolute; top: calc(100% + 1px); left: 0; z-index: 2;
  width: var(--dmr-sidebar-w); height: calc(100vh - 100% - 1px); height: calc(100dvh - 100% - 1px); overflow-y: auto; overscroll-behavior: contain;
  padding: 14px 12px 28px; background: var(--dmr-header-bg); border-right: 1px solid var(--dmr-header-border); }
.dmr-nav-group { display: flex; flex-direction: column; gap: 2px; }
.dmr-nav-group-label { font-size: var(--dmr-fs-caption); line-height: 16px; font-weight: 600; letter-spacing: .3px; color: var(--dmr-header-text-3);
  padding: 0 10px 4px; white-space: nowrap; }
.dmr-nav { position: relative; display: flex; align-items: center; gap: 10px; min-height: 36px; padding: 0 10px; border-radius: 8px;
  color: var(--dmr-header-text-2) !important; text-decoration: none; font-size: var(--dmr-fs-body); font-weight: 500; white-space: nowrap; }
.dmr-nav > .dmr-nav-icon { order: -1; flex: 0 0 auto; font-size: 20px; color: var(--dmr-header-text-3); }
.dmr-nav:hover { background: var(--dmr-header-hover-bg); color: var(--dmr-header-text) !important; opacity: 1; }
.dmr-nav:hover > .dmr-nav-icon { color: var(--dmr-header-text-2); }
/* Current page: tinted fill, brand text at 600 and a 3px brand bar on the left edge (inset shadow), plus aria-current=page. */
.dmr-nav-active { color: var(--dmr-brand-text) !important; background: var(--dmr-header-active-bg); font-weight: 600; box-shadow: inset 3px 0 0 var(--dmr-brand-text); }
.dmr-nav.dmr-nav-active > .dmr-nav-icon { color: var(--dmr-brand-text); }
.dmr-nav-active:hover { background: var(--dmr-header-active-bg); color: var(--dmr-brand-text) !important; }
.dmr-nav-scrim { display: none; position: absolute; top: calc(100% + 1px); left: 0; right: 0; z-index: 1;
  height: calc(100vh - 100% - 1px); height: calc(100dvh - 100% - 1px); background: var(--dmr-scrim); }
/* The sidebar is fixed (it lives in the fixed header); the page background paints the same column, so a long page (and a
   full-page capture) shows the sidebar column all the way down. */
body:has(.dmr-navbar) { background: linear-gradient(90deg, var(--dmr-header-bg) 0 var(--dmr-sidebar-w), var(--dmr-header-border) var(--dmr-sidebar-w)
  calc(var(--dmr-sidebar-w) + 1px), var(--dmr-bg) calc(var(--dmr-sidebar-w) + 1px)); }
.dmr-main { display: flex; flex-direction: column; gap: var(--dmr-space-4); align-self: stretch; min-width: 0;
  margin-left: var(--dmr-sidebar-w); padding: 20px var(--dmr-gutter) 40px; }
.dmr-body { min-width: 0; }
.nicegui-skip-link.dmr-skip-link:focus { z-index: 9000; inset-block-start: 8px; inset-inline-start: 8px; background: var(--dmr-surface);
  color: var(--dmr-brand-text); border: 2px solid var(--dmr-focus); border-radius: 8px; font-weight: 600; box-shadow: var(--dmr-elev-2); }

/* ===================================================================== alert banners (lost) and legacy banner geometry */
.dmr-banners { width: 100%; }
.dmr-banner { width: 100%; padding: 6px 16px; }
.dmr-banner-text { font-size: 15px; line-height: 20px; font-weight: 700; letter-spacing: .3px; }
.dmr-banner-detail { font-size: var(--dmr-fs-hint); line-height: 18px; font-weight: 500; opacity: .95; }
.dmr-banner-warn { background: repeating-linear-gradient(135deg, var(--dmr-banner-standin-a) 0 18px, var(--dmr-banner-standin-b) 18px 36px); color: var(--dmr-banner-standin-text); border-bottom: 2px solid var(--dmr-banner-standin-edge); }
.dmr-banner-danger { background: var(--dmr-banner-danger-bg); color: var(--dmr-banner-danger-text); border-bottom: 2px solid var(--dmr-banner-danger-edge); }
/* Lost vs live share the red: lost adds dark-red diagonal stripes and a thicker bottom edge; live stays solid red. */
.dmr-banner.dmr-banner-lost { background: repeating-linear-gradient(135deg, var(--dmr-banner-danger-bg) 0 12px, var(--dmr-banner-lost-stripe) 12px 24px); border-bottom-width: 3px; }
.nicegui-column.dmr-banner { display: grid; grid-template-columns: auto minmax(0, 1fr); column-gap: var(--dmr-space-3); align-items: center; }
.dmr-banner > .dmr-banner-text { grid-column: 2; grid-row: 1; }
.dmr-banner > .dmr-banner-detail { grid-column: 2; grid-row: 2; }
.dmr-banner > .dmr-banner-icon { grid-column: 1; grid-row: 1 / span 2; font-size: 22px; color: inherit; }
.dmr-standin-tag { display: inline-block; font-size: 18px; font-weight: 800; letter-spacing: .5px; padding: 6px 14px; border-radius: var(--dmr-radius-l); background: var(--dmr-banner-standin-a); color: var(--dmr-banner-standin-text); border: 2px solid var(--dmr-banner-standin-edge); }

/* ===================================================================== compact status strip (22 items in four groups)
   A panel with one row per group: a title rail (group name, worst-tone summary with the attention count, expand button)
   and the group's items as compact "icon label value" chips. Collapsed (the default) a row shows its primary items and
   every item that needs attention (warn, danger, unknown once data exists); the rest unfold per group. Kernel lost with
   data kept: everything shows. Phones (< 768) keep only the items that need attention until a group is opened. */
.dmr-statusbar { position: relative; gap: 0; }
.dmr-chips { display: grid; grid-template-columns: max-content minmax(0, 1fr); width: 100%; background: var(--dmr-surface);
  border: 1px solid var(--dmr-border); border-radius: var(--dmr-radius-l); box-shadow: var(--dmr-elev-1); overflow: hidden; }
.dmr-chip-group { display: grid; grid-column: 1 / -1; grid-template-columns: subgrid; align-items: stretch; }
.dmr-chip-group + .dmr-chip-group { border-top: 1px solid var(--dmr-border); }
.dmr-chip-group-title { display: flex; align-items: center; gap: 6px; min-height: 38px; padding: 4px 8px 4px 14px; background: var(--dmr-surface-2);
  border-right: 1px solid var(--dmr-border); font-size: var(--dmr-fs-caption); line-height: 16px; font-weight: 600; color: var(--dmr-text-2); white-space: nowrap; }
.dmr-chip-group-cards { display: flex; flex-wrap: wrap; align-items: center; gap: 2px 4px; min-width: 0; padding: 4px 8px; }
.dmr-chip-sum { display: inline-flex; align-items: center; gap: 2px; margin-left: 2px; font-size: var(--dmr-fs-caption); font-weight: 700; font-variant-numeric: tabular-nums; }
.dmr-chip-sum__icon { font-size: 15px; }
.dmr-chip-sum--ok { color: var(--dmr-tone-ok-bar); }
.dmr-chip-sum--info { color: var(--dmr-tone-info-bar); }
.dmr-chip-sum--unknown { color: var(--dmr-text-3); }
.dmr-chip-sum--warn { color: var(--dmr-tone-warn-fg); }
.dmr-chip-sum--danger { color: var(--dmr-tone-danger-fg); }
.q-btn.dmr-chip-toggle { margin-left: auto; min-height: 24px; min-width: 24px; width: 24px; height: 24px; padding: 0; color: var(--dmr-text-3); }
.q-btn.dmr-chip-toggle .q-icon { font-size: 18px; }
.dmr-chip-group-full .q-btn.dmr-chip-toggle, .dmr-chips.dmr-stale .q-btn.dmr-chip-toggle { visibility: hidden; }
/* One item: icon (moved first by order), label, value. Neutral when fine; warn and danger carry a tinted fill and a frame,
   danger also a bold value, unknown a dotted frame; the tone icon differs per tone, so colour is never the only cue. */
.dmr-chip { display: inline-flex; align-items: center; gap: 6px; min-height: 28px; max-width: 100%; min-width: 0; padding: 2px 9px 2px 7px;
  border: 1px solid transparent; border-radius: 7px; background: transparent; color: var(--dmr-text); cursor: pointer; outline-offset: 1px; }
.dmr-chip:hover { background: var(--dmr-surface-2); }
.dmr-chip > .dmr-chip-icon { order: -1; flex: 0 0 auto; font-size: 15px; color: var(--dmr-text-3); pointer-events: none; }
.dmr-chip > .dmr-chip-label { font-size: var(--dmr-fs-caption); line-height: 16px; color: var(--dmr-text-3); white-space: nowrap; }
.dmr-chip > .dmr-chip-value { font-size: var(--dmr-fs-hint); line-height: 18px; font-weight: 600; color: var(--dmr-text); font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.dmr-chip.dmr-tone-ok > .dmr-chip-icon { color: var(--dmr-tone-ok-bar); }
.dmr-chip.dmr-tone-info > .dmr-chip-icon { color: var(--dmr-tone-info-bar); }
.dmr-chip.dmr-tone-warn { background: var(--dmr-tone-warn-bg); border-color: var(--dmr-tone-warn-bar); }
.dmr-chip.dmr-tone-warn > .dmr-chip-icon, .dmr-chip.dmr-tone-warn > .dmr-chip-value { color: var(--dmr-tone-warn-fg); }
.dmr-chip.dmr-tone-danger { background: var(--dmr-tone-danger-bg); border-color: var(--dmr-tone-danger-bar); border-width: 1px 1px 1px 3px; }
.dmr-chip.dmr-tone-danger > .dmr-chip-icon, .dmr-chip.dmr-tone-danger > .dmr-chip-value { color: var(--dmr-tone-danger-fg); }
.dmr-chip.dmr-tone-danger > .dmr-chip-value { font-weight: 700; }
.dmr-chip.dmr-tone-unknown { border-style: dotted; border-color: var(--dmr-border-strong); }
.dmr-chip.dmr-tone-unknown > .dmr-chip-value { color: var(--dmr-text-2); }
.dmr-chip.dmr-tone-unknown > .dmr-chip-icon { color: var(--dmr-tone-unknown-bar); }
/* plan 2: summaries only when the width is insufficient; at >= 1440px all 22 items are shown (no collapse, toggle hidden) */
@media (max-width: 1439.98px) {
  .dmr-chips:not(.dmr-stale) .dmr-chip-group:not(.dmr-chip-group-open) .dmr-chip:not(.dmr-chip-primary):not(.dmr-chip-attn) { display: none; }
}
@media (min-width: 1440px) { .q-btn.dmr-chip-toggle { display: none; } }
/* English labels run about 1.6x wider than Chinese. Below 1600px the English top bar goes compact (sign-out and time zone
   keep their accessible names and tooltips); below 1920px the English status bar collapses healthy items (plan 2: summaries when the width
   is insufficient; items that need attention stay visible). */
@media (max-width: 1599.98px) {
  html[lang="en-US"] .q-btn.dmr-logout .q-icon.on-left { margin-right: 0; }
  html[lang="en-US"] .q-btn.dmr-logout .q-btn__content > .block,
  html[lang="en-US"] .dmr-tz__text { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
}
@media (max-width: 1919.98px) {
  html[lang="en-US"] .dmr-chips:not(.dmr-stale) .dmr-chip-group:not(.dmr-chip-group-open) .dmr-chip:not(.dmr-chip-primary):not(.dmr-chip-attn) { display: none; }
  html[lang="en-US"] .q-btn.dmr-chip-toggle { display: inline-flex; }
}
.dmr-chip.dmr-chip-primary > .dmr-chip-label { color: var(--dmr-text-2); }
/* The shell's seat bar sits after the account items, behind a hairline. */
.dmr-chip-group-cards > .dmr-seat-bar { display: inline-flex; flex-wrap: wrap; align-items: center; gap: 6px; min-height: 28px; margin-left: 2px;
  padding-left: 10px; border-left: 1px solid var(--dmr-border); }
.dmr-seat-bar > .dmr-hint { font-size: var(--dmr-fs-caption); color: var(--dmr-text-3); }
.dmr-seat-bar .q-btn { min-height: 26px; padding: 0 10px; font-size: var(--dmr-fs-caption); font-weight: 600; }
/* "Updated at" rides on the strip's top edge as a small tag. Its bottom edge is pinned to that 1px edge (bottom: 100% - 1px),
   so it grows upwards into the page's top padding (>= 16px) and never covers an item, a group toggle or their focus rings
   (items start 6-7px down, rings reach 3-4px outside them), also when text spacing is increased (G5 N5). */
.dmr-updated { position: absolute; top: auto; bottom: calc(100% - 1px); right: 14px; z-index: 1; padding: 0 8px; font-size: 11px; line-height: 14px; font-weight: 500;
  color: var(--dmr-text-3); background: var(--dmr-surface); border: 1px solid var(--dmr-border); border-radius: var(--dmr-radius-pill); font-variant-numeric: tabular-nums; }
.dmr-updated:empty { display: none; }
/* Stale (kernel lost, last data still shown): items get dashed frames over a fine hatch; tones keep their last values. */
.dmr-chips.dmr-stale .dmr-chip { border-style: dashed; border-color: var(--dmr-border-strong);
  background-image: repeating-linear-gradient(135deg, var(--dmr-stale-hatch) 0 2px, transparent 2px 8px); }
.dmr-updated.dmr-updated-stale { color: var(--dmr-warn-text); border-color: var(--dmr-warn-bar); font-weight: 700; }
/* Detail pop-over (QMenu, role=dialog): opened by click or Enter, closed by Esc, focus goes back to the item. */
.q-menu.dmr-chip-pop { display: flex; flex-direction: column; gap: 3px; min-width: 220px; max-width: min(380px, 92vw); margin-top: 6px; padding: 10px 12px;
  background: var(--dmr-surface); color: var(--dmr-text); border: 1px solid var(--dmr-border); border-radius: var(--dmr-radius-l); box-shadow: var(--dmr-elev-2); }
.dmr-chip-pop__title { font-size: var(--dmr-fs-caption); font-weight: 600; color: var(--dmr-text-3); }
.dmr-chip-pop__value { font-size: var(--dmr-fs-body); line-height: 20px; font-weight: 600; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.dmr-chip-pop__detail { font-size: var(--dmr-fs-hint); line-height: 18px; color: var(--dmr-text-2); white-space: pre-line; overflow-wrap: anywhere; }
/* Tone classes (also used on the strip items above): colour variables for any component that wants them. */
.dmr-tone-ok { --dmr-chip-bar: var(--dmr-tone-ok-bar); }
.dmr-tone-info { --dmr-chip-bar: var(--dmr-tone-info-bar); }
.dmr-tone-warn { --dmr-chip-bar: var(--dmr-tone-warn-bar); }
.dmr-tone-danger { --dmr-chip-bar: var(--dmr-tone-danger-bar); }
.dmr-tone-unknown { --dmr-chip-bar: var(--dmr-tone-unknown-bar); }

/* ===================================================================== kit components (components/kit.py) */
.dmr-page-head { display: flex; flex-wrap: wrap; align-items: center; gap: var(--dmr-space-4) var(--dmr-space-6); width: 100%; }
.dmr-page-head__main { display: flex; align-items: center; gap: var(--dmr-space-4); flex: 1 1 320px; min-width: 0; }
.dmr-page-head__icon { flex: 0 0 auto; font-size: 22px; padding: 9px; border-radius: 10px; color: var(--dmr-brand-text); background: var(--dmr-brand-soft); }
.dmr-page-head__text { display: flex; flex-direction: column; min-width: 0; }
.dmr-page-head__title { margin: 0; font-size: var(--dmr-fs-page-title); line-height: 28px; font-weight: 700; letter-spacing: -.1px; color: var(--dmr-text); }
.dmr-page-head__sub { margin-top: 1px; font-size: var(--dmr-fs-hint); line-height: 18px; color: var(--dmr-text-2); }
.dmr-page-head__side { display: flex; flex-wrap: wrap; align-items: center; gap: var(--dmr-space-4); margin-left: auto; }
.dmr-page-head__actions { display: flex; flex-wrap: wrap; align-items: center; gap: var(--dmr-space-3); }
.dmr-page-head__actions:empty { display: none; }
.dmr-fresh { display: inline-flex; align-items: center; gap: 6px; padding: 3px 10px; font-size: var(--dmr-fs-caption); line-height: 16px; color: var(--dmr-text-2);
  background: var(--dmr-surface); border: 1px solid var(--dmr-border); border-radius: var(--dmr-radius-pill); font-variant-numeric: tabular-nums; white-space: nowrap; }
.dmr-fresh.dmr-fresh-stale { color: var(--dmr-tone-warn-fg); background: var(--dmr-tone-warn-bg); border-color: var(--dmr-tone-warn-bar); font-weight: 600; }
.dmr-kpi-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: var(--dmr-space-4); width: 100%; }
.dmr-kpi { position: relative; display: flex; flex-direction: column; gap: 4px; min-width: 0; padding: 14px 16px; background: var(--dmr-surface);
  border: 1px solid var(--dmr-border); border-radius: var(--dmr-radius-l); box-shadow: var(--dmr-elev-1); }
.dmr-kpi__head { display: flex; align-items: center; gap: 6px; min-width: 0; }
.dmr-kpi__icon { font-size: 16px; color: var(--dmr-text-3); }
.dmr-kpi__label { font-size: var(--dmr-fs-caption); line-height: 16px; font-weight: 500; color: var(--dmr-text-2); }
.dmr-kpi__value { font-size: var(--dmr-fs-kpi); line-height: 30px; font-weight: 700; letter-spacing: -.3px; color: var(--dmr-text); overflow-wrap: anywhere; }
.dmr-kpi__sub, .dmr-kpi__hint { font-size: var(--dmr-fs-caption); line-height: 16px; color: var(--dmr-text-3); }
.dmr-kpi--ok { box-shadow: inset 3px 0 0 var(--dmr-tone-ok-bar), var(--dmr-elev-1); }
.dmr-kpi--info, .dmr-kpi--brand { box-shadow: inset 3px 0 0 var(--dmr-tone-info-bar), var(--dmr-elev-1); }
.dmr-kpi--warn { box-shadow: inset 3px 0 0 var(--dmr-tone-warn-bar), var(--dmr-elev-1); background: linear-gradient(90deg, var(--dmr-tone-warn-bg), var(--dmr-surface) 70%); }
.dmr-kpi--danger { box-shadow: inset 4px 0 0 var(--dmr-tone-danger-bar), var(--dmr-elev-1); background: linear-gradient(90deg, var(--dmr-tone-danger-bg), var(--dmr-surface) 70%); }
.dmr-kpi--unknown { border-style: dashed; }
.dmr-val--up { color: var(--dmr-up); }
.dmr-val--down { color: var(--dmr-down); }
.dmr-val--flat { color: var(--dmr-flat); }
.dmr-val--warn { color: var(--dmr-warn-text); }
.dmr-val--danger { color: var(--dmr-danger-text); }
.dmr-val--muted { color: var(--dmr-text-3); }
.dmr-panel { display: flex; flex-direction: column; width: 100%; min-width: 0; background: var(--dmr-surface); border: 1px solid var(--dmr-border);
  border-radius: var(--dmr-radius-l); box-shadow: var(--dmr-elev-1); }
.dmr-panel__head { display: flex; flex-wrap: wrap; align-items: center; gap: var(--dmr-space-3) var(--dmr-space-4); min-height: 48px; padding: 10px 16px;
  border-bottom: 1px solid var(--dmr-border); }
.dmr-panel__heading { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 10px; flex: 1 1 auto; min-width: 0; }
.dmr-panel__icon { align-self: center; font-size: 18px; color: var(--dmr-text-3); }
.dmr-panel__title { margin: 0; font-size: 15px; line-height: 22px; font-weight: 650; color: var(--dmr-text); }
.dmr-panel__sub { font-size: var(--dmr-fs-caption); line-height: 16px; color: var(--dmr-text-3); }
.dmr-panel__actions { display: flex; flex-wrap: wrap; align-items: center; gap: var(--dmr-space-3); margin-left: auto; }
.dmr-panel__actions:empty { display: none; }
.dmr-panel__body { display: flex; flex-direction: column; gap: var(--dmr-space-4); min-width: 0; padding: 14px 16px; }
.dmr-panel--flush > .dmr-panel__body { padding: 0; }
.dmr-panel--warn { box-shadow: inset 3px 0 0 var(--dmr-tone-warn-bar), var(--dmr-elev-1); }
.dmr-panel--danger { box-shadow: inset 4px 0 0 var(--dmr-tone-danger-bar), var(--dmr-elev-1); }
.dmr-panel--ok { box-shadow: inset 3px 0 0 var(--dmr-tone-ok-bar), var(--dmr-elev-1); }
.dmr-panel--info, .dmr-panel--brand { box-shadow: inset 3px 0 0 var(--dmr-tone-info-bar), var(--dmr-elev-1); }
.dmr-badge, .dmr-pill { display: inline-flex; align-items: center; gap: 4px; max-width: 100%; padding: 1px 8px; border: 1px solid var(--dmr-border);
  font-size: var(--dmr-fs-caption); line-height: 18px; font-weight: 600; white-space: nowrap; vertical-align: middle;
  color: var(--dmr-text-2); background: var(--dmr-surface-2); }
.dmr-badge { border-radius: var(--dmr-radius-s); }
.dmr-pill { border-radius: var(--dmr-radius-pill); padding: 3px 10px 3px 8px; }
.dmr-badge__icon, .dmr-pill__icon { font-size: 15px; }
.dmr-badge__text, .dmr-pill__text { overflow: hidden; text-overflow: ellipsis; }
.dmr-badge--brand, .dmr-pill--brand { color: var(--dmr-brand-text); background: var(--dmr-brand-soft); border-color: var(--dmr-brand-border); }
.dmr-badge--ok, .dmr-pill--ok { color: var(--dmr-tone-ok-fg); background: var(--dmr-tone-ok-bg); border-color: var(--dmr-tone-ok-bar); }
.dmr-badge--info, .dmr-pill--info { color: var(--dmr-tone-info-fg); background: var(--dmr-tone-info-bg); border-color: var(--dmr-tone-info-bar); }
.dmr-badge--warn, .dmr-pill--warn { color: var(--dmr-tone-warn-fg); background: var(--dmr-tone-warn-bg); border-color: var(--dmr-tone-warn-bar); }
.dmr-badge--danger, .dmr-pill--danger { color: var(--dmr-tone-danger-fg); background: var(--dmr-tone-danger-bg); border-color: var(--dmr-tone-danger-bar); }
.dmr-badge--unknown, .dmr-pill--unknown { color: var(--dmr-tone-unknown-fg); background: var(--dmr-tone-unknown-bg); border-color: var(--dmr-border-strong); border-style: dotted; }
/* Status dot: colour plus shape (ok/info circle, warn diamond, danger square, unknown hollow ring). */
.dmr-dot { display: inline-flex; align-items: center; gap: 6px; font-size: var(--dmr-fs-caption); color: var(--dmr-text-2); }
.dmr-dot__mark { flex: 0 0 auto; width: 9px; height: 9px; border-radius: 50%; background: var(--dmr-dot-c, var(--dmr-text-3)); box-shadow: 0 0 0 3px var(--dmr-dot-halo, transparent); }
.dmr-dot--ok { --dmr-dot-c: var(--dmr-tone-ok-bar); --dmr-dot-halo: color-mix(in srgb, var(--dmr-tone-ok-bar) 20%, transparent); }
.dmr-dot--info, .dmr-dot--brand { --dmr-dot-c: var(--dmr-tone-info-bar); --dmr-dot-halo: color-mix(in srgb, var(--dmr-tone-info-bar) 20%, transparent); }
.dmr-dot--warn { --dmr-dot-c: var(--dmr-tone-warn-bar); --dmr-dot-halo: color-mix(in srgb, var(--dmr-tone-warn-bar) 22%, transparent); }
.dmr-dot--warn .dmr-dot__mark { border-radius: 2px; transform: rotate(45deg) scale(.9); }
.dmr-dot--danger { --dmr-dot-c: var(--dmr-tone-danger-bar); --dmr-dot-halo: color-mix(in srgb, var(--dmr-tone-danger-bar) 24%, transparent); }
.dmr-dot--danger .dmr-dot__mark { border-radius: 2px; }
.dmr-dot--unknown .dmr-dot__mark, .dmr-dot--neutral .dmr-dot__mark { background: transparent; border: 2px solid var(--dmr-tone-unknown-bar); }
.dmr-meter { display: flex; flex-direction: column; gap: 6px; min-width: 0; }
.dmr-meter__head { display: flex; align-items: baseline; gap: var(--dmr-space-3); }
.dmr-meter__label { flex: 1 1 auto; min-width: 0; font-size: var(--dmr-fs-caption); line-height: 16px; color: var(--dmr-text-2); }
.dmr-meter__value { font-size: var(--dmr-fs-caption); line-height: 16px; font-weight: 600; color: var(--dmr-text); white-space: nowrap; }
.dmr-meter__track { height: 6px; border-radius: var(--dmr-radius-pill); background: var(--dmr-surface-3); overflow: hidden; }
.dmr-meter__fill { height: 100%; border-radius: inherit; background: var(--dmr-meter-c, var(--dmr-text-3)); transition: width .3s ease; }
.dmr-meter--ok { --dmr-meter-c: var(--dmr-tone-ok-bar); }
.dmr-meter--warn { --dmr-meter-c: var(--dmr-tone-warn-bar); }
.dmr-meter--danger { --dmr-meter-c: var(--dmr-tone-danger-bar); }
.dmr-meter--danger .dmr-meter__value { color: var(--dmr-danger-text); }
.dmr-meter--unknown .dmr-meter__track { background-image: repeating-linear-gradient(135deg, var(--dmr-stale-hatch) 0 3px, transparent 3px 6px); }
.dmr-empty-state { display: flex; flex-direction: column; align-items: center; gap: 6px; width: 100%; padding: 40px 24px; text-align: center;
  background: var(--dmr-surface); border: 1px dashed var(--dmr-border-strong); border-radius: var(--dmr-radius-l); }
.dmr-empty-state__icon { margin-bottom: 6px; padding: 10px; font-size: 30px; border-radius: 12px; color: var(--dmr-text-3); background: var(--dmr-surface-2); }
.dmr-empty-state__title { font-size: 15px; line-height: 22px; font-weight: 600; color: var(--dmr-text); }
.dmr-empty-state__desc { max-width: 560px; font-size: var(--dmr-fs-hint); line-height: 20px; color: var(--dmr-text-2); }
.dmr-empty-state--compact { flex-direction: row; align-items: center; gap: 12px; padding: 12px 16px; text-align: left; }
.dmr-empty-state--compact .dmr-empty-state__icon { margin: 0; padding: 6px; font-size: 20px; }
.dmr-skeleton { display: flex; flex-direction: column; gap: 10px; width: 100%; padding: 4px 0; }
.dmr-skeleton__line { height: 12px; border-radius: 6px; background: linear-gradient(90deg, var(--dmr-surface-2) 0%, var(--dmr-surface-3) 50%, var(--dmr-surface-2) 100%);
  background-size: 200% 100%; animation: dmr-shimmer 1.4s ease-in-out infinite; }
.dmr-skeleton__line--short { width: 58%; }
.dmr-skeleton--block .dmr-skeleton__line { height: 200px; border-radius: var(--dmr-radius-l); }
@keyframes dmr-shimmer { from { background-position: 100% 0; } to { background-position: -100% 0; } }
.dmr-dl { display: grid; grid-template-columns: repeat(var(--dmr-dl-cols, 2), minmax(0, 1fr)); column-gap: var(--dmr-space-6); width: 100%; margin: 0; }
.dmr-dl--c1 { --dmr-dl-cols: 1; } .dmr-dl--c2 { --dmr-dl-cols: 2; } .dmr-dl--c3 { --dmr-dl-cols: 3; } .dmr-dl--c4 { --dmr-dl-cols: 4; }
.dmr-dl__item { display: flex; align-items: baseline; gap: var(--dmr-space-4); min-width: 0; padding: 7px 0; border-bottom: 1px dashed var(--dmr-border); }
.dmr-dl__term { flex: 0 1 auto; max-width: 55%; margin: 0; font-size: var(--dmr-fs-hint); line-height: 18px; color: var(--dmr-text-2); }
.dmr-dl__desc { min-width: 0; margin: 0 0 0 auto; font-size: var(--dmr-fs-hint); line-height: 18px; font-weight: 600; text-align: right; overflow-wrap: anywhere; }
.q-tabs.dmr-tabs { width: 100%; color: var(--dmr-text-2); border-bottom: 1px solid var(--dmr-border); }
.dmr-tabs .q-tab { min-height: 40px; padding: 0 12px; font-size: var(--dmr-fs-hint); font-weight: 600; text-transform: none; }
.text-dmr-brand-text { color: var(--dmr-brand-text); }
.text-dmr-brand { color: var(--dmr-brand); }
.bg-dmr-brand { background: var(--dmr-brand); }

/* ===================================================================== page content (v2 classes, v3 look) */
.dmr-h2 { font-size: var(--dmr-fs-section); line-height: 24px; font-weight: 600; color: var(--dmr-text); }
/* Page title (20/28/700) on each page's own title row; section titles keep dmr-h2 (16/24/600). Body sections are 12px
   apart (column gap); a section title directly inside a column adds 4px above itself, so sections read ~16px apart. */
.dmr-h2.dmr-page-title { font-size: var(--dmr-fs-page-title); line-height: 28px; font-weight: 700; letter-spacing: -.1px; }
.dmr-main .nicegui-column > .dmr-h2 { margin-top: var(--dmr-space-2); }
.dmr-hint, .dmr-empty, .dmr-meaning, .dmr-reason { font-size: var(--dmr-fs-hint); line-height: 18px; color: var(--dmr-text-2); }
.dmr-reason { font-weight: 500; }
/* Empty vs loading are two states (K-31). Empty: a quiet panel where the table would be. Loading: the same panel with a
   dashed border, at least 48px tall and a slow background pulse (off under reduced motion). */
.dmr-empty { display: block; align-self: stretch; box-sizing: border-box; background: var(--dmr-surface-2);
             border: 1px solid var(--dmr-border); border-radius: var(--dmr-radius-l); padding: var(--dmr-space-4) var(--dmr-space-5); }
.dmr-empty.dmr-loading { border-style: dashed; min-height: 48px; animation: dmr-loading-pulse 1.6s ease-in-out infinite alternate; }
@keyframes dmr-loading-pulse { from { background-color: var(--dmr-surface-2); } to { background-color: var(--dmr-surface); } }
@media (prefers-reduced-motion: reduce) { .dmr-empty.dmr-loading { animation: none; } }
/* Seat bar: a refusal message (only text it ever shows) reads as a warning. */
.dmr-hint.dmr-seat-message:not(:empty) { color: var(--dmr-warn-text); font-weight: 500; }
.dmr-readonly { font-size: 13px; padding: 2px 10px; border-radius: var(--dmr-radius-s); background: var(--dmr-tone-warn-bg); color: var(--dmr-tone-warn-fg); border: 1px solid var(--dmr-tone-warn-bar); }
.dmr-part-errors { font-size: 13px; color: var(--dmr-danger-text); }
/* Error lines: partition errors and field errors are danger text with a 3px danger left bar and 6px inset while they hold
   text; empty, they take no space. The login error keeps its reserved line (no jump) and gets the same bar when shown. */
.dmr-part-errors:empty, .dmr-field-error:empty { display: none; }
.dmr-field-error:not(:empty) { color: var(--dmr-danger-text); }
.dmr-part-errors:not(:empty), .dmr-field-error:not(:empty), .dmr-login-error:not(:empty) {
  border-left: 3px solid var(--dmr-danger-text); padding-left: 8px; }
.dmr-part-errors:not(:empty) { padding: 8px 12px; background: var(--dmr-tone-danger-bg); border-radius: 0 var(--dmr-radius-m) var(--dmr-radius-m) 0; }
/* P-91 reconnect notice (right under the partition error line): danger text at 600 with the same left bar; empty, no space. */
.dmr-reconnect-notice:empty { display: none; }
.dmr-reconnect-notice:not(:empty) { font-size: var(--dmr-fs-body); line-height: 20px; color: var(--dmr-danger-text); font-weight: 600;
  border-left: 3px solid var(--dmr-danger-text); padding: 8px 12px; background: var(--dmr-tone-danger-bg); border-radius: 0 var(--dmr-radius-m) var(--dmr-radius-m) 0; }
/* Operation cards (overview): cards in a row share one height; the disable reason, when shown, is warning text at 500
   with a 3px left bar, and one line is always kept for it. */
.dmr-ops { display: flex; flex-wrap: wrap; gap: var(--dmr-space-4); align-items: stretch; }
.dmr-op { min-width: 210px; flex: 1 1 210px; gap: 6px; border-radius: var(--dmr-radius-l); padding: 14px 16px; background: var(--dmr-surface);
  border-color: var(--dmr-border); box-shadow: var(--dmr-elev-1); }
.dmr-op .dmr-meaning { color: var(--dmr-text-2); }
.dmr-op .dmr-reason { min-height: 18px; }
.dmr-op .dmr-reason:not(:empty) { color: var(--dmr-warn-text); font-weight: 500; border-left: 3px solid var(--dmr-warn-text); padding-left: 6px; }
/* Position operation rows: the row name is 14/20/600 with tabular figures, at least 280px inside the two operation sections. */
.dmr-rowop-name { font-size: var(--dmr-fs-body); line-height: 20px; font-weight: 600; }
.dmr-rowops .dmr-rowop-name { min-width: 280px; font-variant-numeric: tabular-nums; }
.dmr-rowops .dmr-reason:not(:empty) { color: var(--dmr-warn-text); font-weight: 500; border-left: 3px solid var(--dmr-warn-text); padding-left: 6px; }
/* Positions: a group whose slot shows only the empty panel closes up (title, hint and empty text all stay, K-45). */
.dmr-main .nicegui-column:not(.dmr-rowops):has(> .dmr-h2 + .dmr-hint + .nicegui-column > .dmr-empty:not(.dmr-loading)) { gap: var(--dmr-space-1); }
.dmr-main .nicegui-column:not(.dmr-rowops):has(> .dmr-h2 + .dmr-hint + .nicegui-column > .dmr-empty:not(.dmr-loading)) > .dmr-h2 { margin-top: 0; }
.dmr-main .nicegui-column:not(.dmr-rowops):has(> .dmr-h2 + .dmr-hint + .nicegui-column > .dmr-empty:not(.dmr-loading)) .dmr-empty {
  padding: var(--dmr-space-2) var(--dmr-space-4); }
/* Allowed-operations table (overview): a neutral ledger, the kernel's view - surface table, 13px cells, 600 headers. */
.q-table__container.dmr-ledger { background: var(--dmr-surface); color: var(--dmr-text); border-color: var(--dmr-border); box-shadow: var(--dmr-elev-1); }
.dmr-ledger .q-table th { font-size: 12px; font-weight: 600; color: var(--dmr-text-2); background: var(--dmr-surface-2); }
.dmr-ledger .q-table td { font-size: 13px; color: var(--dmr-text); }
.dmr-ledger .q-table th, .dmr-ledger .q-table td { border-color: var(--dmr-border); }
.dmr-h2.dmr-section-rule { align-self: stretch; border-top: 1px solid var(--dmr-border); padding-top: var(--dmr-space-5); }
/* Dialogs: 560px (close-all and switch: 720px), never wider than 94vw; full width on phones (breakpoint block). */
.dmr-dialog { min-width: min(560px, 94vw); max-width: 94vw; gap: var(--dmr-space-4); padding: 20px 24px; border-radius: 12px;
  background: var(--dmr-surface); color: var(--dmr-text); box-shadow: var(--dmr-elev-2); }
.dmr-dialog.dmr-dialog-wide { min-width: min(720px, 94vw); }
.dmr-progress { color: var(--dmr-tone-info-fg); font-weight: 500; font-variant-numeric: tabular-nums; }
.dmr-progress:empty { display: none; }
/* Preview areas (partial preview, start self-checks, close-all lists, switch summary): surface-2 panel with a thin border,
   tabular figures, line breaks kept. An empty preview takes no space; consecutive non-empty previews join into one panel. */
.dmr-preview { display: block; align-self: stretch; box-sizing: border-box; background: var(--dmr-surface-2); border: 1px solid var(--dmr-border);
               border-radius: var(--dmr-radius-m); padding: var(--dmr-space-3) var(--dmr-space-4); white-space: pre-line; font-variant-numeric: tabular-nums; }
.dmr-preview:empty { display: none; }
.dmr-preview:not(:empty) + .dmr-preview:not(:empty) { margin-top: calc(-1 * var(--dmr-space-4) - 1px); border-top-left-radius: 0; border-top-right-radius: 0; }
.dmr-preview:not(:empty):has(+ .dmr-preview:not(:empty)) { border-bottom-left-radius: 0; border-bottom-right-radius: 0; }
.dmr-checks { font-size: var(--dmr-fs-hint); line-height: 20px; }
/* Dialog result line, three looks (text unchanged): ok -> ok tone + 4px solid left bar; refused -> danger tone + 6px solid bar
   + 700; unknown (kernel unreachable) -> unknown tone + 4px dotted bar. Borders, not shadows (forced colours keep them). */
.dmr-msg.dmr-result-ok:not(:empty), .dmr-msg.dmr-result-refused:not(:empty), .dmr-msg.dmr-result-unknown:not(:empty) {
  align-self: stretch; box-sizing: border-box; padding: var(--dmr-space-2) var(--dmr-space-3) var(--dmr-space-2) 10px; border-radius: var(--dmr-radius-s); }
.dmr-msg.dmr-result-ok:not(:empty) { background: var(--dmr-tone-ok-bg); color: var(--dmr-tone-ok-fg); border-left: 4px solid var(--dmr-tone-ok-bar); }
.dmr-msg.dmr-result-refused:not(:empty) { background: var(--dmr-tone-danger-bg); color: var(--dmr-tone-danger-fg); border-left: 6px solid var(--dmr-tone-danger-bar); font-weight: 700; }
.dmr-msg.dmr-result-unknown:not(:empty) { background: var(--dmr-tone-unknown-bg); color: var(--dmr-tone-unknown-fg); border-left: 4px dotted var(--dmr-tone-unknown-bar); }
.dmr-msg.dmr-result-unknown.dmr-refusal:not(:empty) { color: var(--dmr-danger-text); font-weight: 600; }
.dmr-refusal { color: var(--dmr-danger-text); font-weight: 600; font-size: 14px; opacity: 1; }
.dmr-msg { font-size: 13px; min-height: 18px; white-space: pre-line; }
/* Input widths (on the Quasar field root): contract 160px, date 180px. Filter rows wrap when narrow. */
.q-field.dmr-w-symbol { width: 160px; }
.q-field.dmr-w-date { width: 180px; }
.dmr-neg { color: var(--dmr-down); font-weight: 600; }
.dmr-pos { color: var(--dmr-up); font-weight: 600; }
.dmr-warn-text { color: var(--dmr-warn-text); font-weight: 600; }
/* Status text cells (no protection, alert levels, watchlist status) use the status colours, not the up/down sentiment
   tokens: the status class is appended after the old class, and the two-class selectors win over .dmr-neg / .dmr-pos. */
.dmr-status-ok, .dmr-pos.dmr-status-ok { color: var(--dmr-tone-ok-fg); font-weight: 600; }
.dmr-status-warn, .dmr-warn-text.dmr-status-warn { color: var(--dmr-warn-text); font-weight: 600; }
.dmr-status-danger, .dmr-neg.dmr-status-danger { color: var(--dmr-danger-text); font-weight: 700; }
.dmr-wl-summary .dmr-status-ok { border-left: 4px solid var(--dmr-tone-ok-bar); padding-left: var(--dmr-space-3); }
.dmr-wl-summary .dmr-status-warn { border-left: 6px double var(--dmr-tone-warn-bar); padding-left: 6px; }
.dmr-wl-summary .dmr-hint { font-variant-numeric: tabular-nums; }
/* Monospace family only (JSON before/after cells, key names, logs); the size stays that of the surrounding text. */
.dmr-mono { font-family: var(--dmr-font-mono); }
.dmr-big-row { display: flex; flex-wrap: wrap; gap: var(--dmr-space-4); width: 100%; }
.dmr-big { min-width: 200px; flex: 1 1 200px; border: 1px solid var(--dmr-border); background: var(--dmr-surface); border-radius: var(--dmr-radius-l);
  padding: 14px 18px; gap: var(--dmr-space-1); box-shadow: var(--dmr-elev-1); }
.dmr-big-label { font-size: var(--dmr-fs-hint); color: var(--dmr-text-2); }
/* P-10: once the operator picks light or dark the server knows the scheme, so the chart is rebuilt with that theme and its
   panel takes the page surface token. Following the system, the server cannot know, so the white paper panel stays. */
.nicegui-echart.dmr-chart-surface.dmr-chart-themed { background-color: var(--dmr-surface); }
/* K-line chart: a white paper panel in both schemes (--dmr-chart-surface; ECharts keeps its light default text), 1px border,
   radius 10. Height follows the viewport between 420 and 620px. background-color only, so the kernel-lost hatch still shows. */
.nicegui-echart.dmr-chart-surface { background-color: var(--dmr-chart-surface); border: 1px solid var(--dmr-border);
                                    border-radius: var(--dmr-radius-l); height: clamp(420px, calc(100vh - 300px), 620px); }
/* Stats headline numbers: display size 30/38/700 with tabular figures; class names unchanged (K-60). */
.dmr-big-value { font-size: var(--dmr-fs-display); font-weight: 700; line-height: 38px; letter-spacing: -.4px; font-variant-numeric: tabular-nums; }
.dmr-detail-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(190px, 1fr)); gap: var(--dmr-space-3); width: 100%; }
.dmr-detail { border: 1px solid var(--dmr-border); background: var(--dmr-surface); border-radius: var(--dmr-radius-m); padding: 8px 12px; gap: 0; }
.dmr-detail-value { font-size: var(--dmr-fs-section); font-weight: 600; font-variant-numeric: tabular-nums; }
.m3-opt { border: 1px solid var(--dmr-border); border-radius: var(--dmr-radius-pill); padding: var(--dmr-space-1) var(--dmr-space-4); font-size: var(--dmr-fs-hint); color: var(--dmr-text-2); }
.m3-opt-current { background: var(--dmr-inverse-bg); color: var(--dmr-inverse-text); border-color: var(--dmr-inverse-bg); font-weight: 700; opacity: 1; }
/* Settings page: items in a two-column grid from 1280px up (one column below); DOM order unchanged. */
.dmr-cfg-list > .dmr-cfg-group-title, .dmr-cfg-list > .dmr-cfg-span { grid-column: 1 / -1; }
.dmr-main .dmr-cfg-list > .dmr-h2.dmr-cfg-group-title { align-self: stretch; font-size: 16px; line-height: 24px; font-weight: 700;
  background: var(--dmr-surface-2); border-top: 2px solid var(--dmr-border-strong); padding: var(--dmr-space-2) var(--dmr-space-3);
  margin-top: var(--dmr-space-3); border-radius: 0 0 var(--dmr-radius-m) var(--dmr-radius-m); }
.dmr-main .dmr-cfg-list > .dmr-h2.dmr-cfg-group-title:first-child { margin-top: 0; }
.nicegui-column.dmr-cfg-item { background: var(--dmr-surface); border: 1px solid var(--dmr-border); border-radius: var(--dmr-radius-l);
                               padding: 12px 14px; box-shadow: var(--dmr-elev-1); }
.dmr-cfg-item > .dmr-reason:empty { display: none; }
.dmr-cfg-key { font-family: var(--dmr-font-mono); font-size: var(--dmr-fs-hint); }
.dmr-current { font-size: var(--dmr-fs-body); line-height: 20px; font-weight: 600; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.dmr-reason.dmr-reason-warn:not(:empty) { color: var(--dmr-warn-text); border-left: 3px solid var(--dmr-warn-text); padding-left: 6px; }
/* P-14 settings tools: one full-width surface band above the item list holding the search field and the group jump links. */
.dmr-cfg-tools { align-self: stretch; display: flex; flex-wrap: wrap; align-items: center; gap: var(--dmr-space-3) var(--dmr-space-5);
                 background: var(--dmr-surface); border: 1px solid var(--dmr-border); border-radius: var(--dmr-radius-l);
                 padding: var(--dmr-space-3) var(--dmr-space-4); box-shadow: var(--dmr-elev-1); }
.q-field.dmr-cfg-search { width: 280px; max-width: 100%; }
.dmr-cfg-search-icon { font-size: 20px; color: var(--dmr-text-2); }
.dmr-cfg-nav { display: flex; flex-wrap: wrap; align-items: center; gap: var(--dmr-space-2) var(--dmr-space-3); flex: 1 1 auto; min-width: 0; }
.dmr-cfg-nav-caption { font-size: var(--dmr-fs-hint); line-height: 18px; color: var(--dmr-text-2); white-space: nowrap; }
.dmr-cfg-nav-links { display: flex; flex-wrap: wrap; gap: var(--dmr-space-2); }
a.dmr-cfg-nav-link { display: inline-block; font-size: var(--dmr-fs-hint); line-height: 18px; padding: var(--dmr-space-2) 10px;
                     border: 1px solid var(--dmr-border); border-radius: var(--dmr-radius-pill); background: var(--dmr-surface);
                     color: var(--dmr-action-text); text-decoration: none; white-space: nowrap; }
a.dmr-cfg-nav-link:hover { background: var(--dmr-selected-bg); border-color: var(--dmr-selected-border); text-decoration: underline; }
/* Jump target: NiceGUI's header keeps the page's scroll-padding-top equal to its own height, so 12px to spare is enough. */
.dmr-cfg-list > .dmr-cfg-group-title { scroll-margin-top: var(--dmr-space-4); }
/* Unsaved: a warning-text tag with a dashed outline after the save button, and the card takes a warn border plus a 3px
   inset left bar, so the state reads without colour too (the word, the dashed outline, the bar). */
.dmr-cfg-unsaved { font-size: var(--dmr-fs-hint); line-height: 18px; font-weight: 600; color: var(--dmr-warn-text);
                   border: 1px dashed var(--dmr-warn-bar); border-radius: var(--dmr-radius-pill); padding: 1px var(--dmr-space-3); white-space: nowrap; }
.nicegui-column.dmr-cfg-item.dmr-cfg-item-unsaved { border-color: var(--dmr-warn-bar); box-shadow: inset 3px 0 0 var(--dmr-warn-bar); }
.q-card.dmr-card-bypass { border-left: 6px double var(--dmr-tone-warn-bar); }
.q-field.dmr-w-input { width: 200px; }
.q-card { background: var(--dmr-surface); border-radius: var(--dmr-radius-l); }
.q-card--bordered, .q-card.q-card--flat { border-color: var(--dmr-border); }
.q-btn.q-btn--rectangle { border-radius: var(--dmr-radius-m); }
.q-table__container { border-radius: var(--dmr-radius-l); }
/* Button hierarchy: color=/text-color= props make Quasar emit bg-<name> / text-<name>; these classes give them values. */
.bg-dmr-action { background: var(--dmr-action); }
.text-dmr-on-action { color: var(--dmr-on-action); }
.text-dmr-action-text { color: var(--dmr-action-text); }
.bg-dmr-danger { background: var(--dmr-danger); }
.text-dmr-on-danger { color: var(--dmr-on-danger); }
.text-dmr-danger-text { color: var(--dmr-danger-text); }
.text-dmr-warn-text { color: var(--dmr-warn-text); }
.text-dmr-header-text-2 { color: var(--dmr-header-text-2); }
.q-btn { font-weight: 600; letter-spacing: .1px; }
.q-btn.bg-dmr-action { box-shadow: 0 1px 2px rgba(16,24,40,.18), inset 0 1px 0 rgba(255,255,255,.12); }
.dmr-btn-danger { font-weight: 700; }
/* Geometric cues are inset box-shadows collected in --dmr-btn-cue (so a focus ring can be appended). */
.dmr-btn-danger.bg-dmr-danger { --dmr-btn-cue: inset 0 -3px 0 var(--dmr-danger-edge); }
.dmr-btn-danger.q-btn--outline { --dmr-btn-cue: inset 0 0 0 2px currentColor; }
.dmr-btn-warn { --dmr-btn-cue: inset 4px 0 0 var(--dmr-warn-bar); }
/* Selected option: Quasar forces outline buttons to a transparent background, so the fill is an inset shadow too. */
.q-btn.dmr-selected { --dmr-btn-cue: inset 0 0 0 2px var(--dmr-selected-border), inset 0 -4px 0 var(--dmr-selected-border), inset 0 0 0 999px var(--dmr-selected-bg); font-weight: 600; }
.q-btn.dmr-selected.dmr-btn-danger { --dmr-btn-cue: inset 0 0 0 2px currentColor, inset 0 -4px 0 currentColor, inset 0 0 0 999px var(--dmr-selected-bg); font-weight: 700; }
.q-btn.dmr-btn-danger, .q-btn.dmr-btn-warn, .q-btn.dmr-selected { box-shadow: var(--dmr-btn-cue, none); }
/* Switch dialog: the model already active gets a 2px info-colour left bar; it stays clickable (the kernel decides). */
.q-btn.dmr-opt-current-model { --dmr-btn-cue: inset 2px 0 0 var(--dmr-tone-info-bar); box-shadow: var(--dmr-btn-cue); }
.q-btn.dmr-opt-current-model.dmr-selected { --dmr-btn-cue: inset 2px 0 0 var(--dmr-tone-info-bar), inset 0 0 0 2px var(--dmr-selected-border),
            inset 0 -4px 0 var(--dmr-selected-border), inset 0 0 0 999px var(--dmr-selected-bg); }
@media (forced-colors: active) { .q-btn.dmr-opt-current-model { border-left-width: 3px; border-left-style: solid; } }
/* Disabled (Quasar keeps its opacity .7): solid fills turn neutral; every level shows a 1px dashed frame. Quasar's
   .no-outline blocks outlines on buttons, so the frame is a border reserved transparent on all levels (no layout shift). */
.q-btn[class*="bg-dmr-"], .q-btn[class*="text-dmr-"] { border: 1px solid transparent; }
.q-btn.disabled.bg-dmr-action, .q-btn.disabled.bg-dmr-danger { background: var(--dmr-surface-2); color: var(--dmr-text-2); box-shadow: none; }
.q-btn.disabled[class*="bg-dmr-"], .q-btn.disabled[class*="text-dmr-"] { border-style: dashed; border-color: var(--dmr-border-strong); }
.dmr-seg .q-btn.disabled.dmr-seg-btn { border-color: transparent; }
.q-btn.q-btn--dense[class*="dmr-"] { min-height: 28px; min-width: 24px; }
/* List-item option (one per position in the partial-close picker): full width of the dialog, text left aligned. */
.q-btn.dmr-btn-block { align-self: stretch; }
/* Inputs: outlined fields take the token frame (>= 3:1) and the brand focus colour; standard fields draw their underline in
   the same token (plan 6 / WCAG 1.4.11; Quasar's hover and focus lines still take over on top). */
.q-field--outlined .q-field__control { border-radius: var(--dmr-radius-m); }
.q-field--outlined .q-field__control:before { border-color: var(--dmr-border-strong); }
.q-field--standard .q-field__control:before { border-bottom-color: var(--dmr-border-strong); }
.nicegui-aggrid { --ag-wrapper-border-radius: var(--dmr-radius-l); }
/* Grid container height follows the grid (every grid here is domLayout autoHeight); see V-43. */
.nicegui-aggrid { height: auto; }
.nicegui-aggrid .ag-layout-auto-height .ag-center-cols-viewport, .nicegui-aggrid .ag-layout-auto-height .ag-center-cols-container { min-height: 0; }
/* AG Grid theme parameters: one rule for both schemes, every colour a --dmr-* token. 34px rows and header, 13px text,
   4px spacing base, 600 header text on surface-2, tabular figures. Hover is a translucent wash so risk-row tints stay visible. */
.nicegui-aggrid { --ag-row-height: 34px; --ag-header-height: 34px; --ag-font-size: 13px; --ag-spacing: 4px; --ag-font-family: var(--dmr-font);
                  --ag-background-color: var(--dmr-surface); --ag-foreground-color: var(--dmr-text); --ag-header-background-color: var(--dmr-surface-2);
                  --ag-header-foreground-color: var(--dmr-text-2); --ag-header-font-weight: 600; --ag-border-color: var(--dmr-border);
                  --ag-row-border-color: var(--dmr-border); --ag-row-hover-color: var(--dmr-row-hover-bg);
                  --ag-selected-row-background-color: var(--dmr-selected-bg); font-variant-numeric: tabular-nums; }
/* Focus ring: 2px solid, 2px outside. Programmatic-focus containers (tabindex -1: dialog inner, layout) stay ring-less. */
:focus-visible { outline: 2px solid var(--dmr-focus); outline-offset: 2px; }
[tabindex="-1"]:focus-visible { outline: none; }
.dmr-header :focus-visible { outline-color: var(--dmr-header-focus); }
/* Quasar's .no-outline (buttons, toggles, checkboxes) blocks outlines from its top layer: same ring drawn as a 2px gap + 2px box-shadow. */
.no-outline:not([tabindex="-1"]):focus-visible { box-shadow: var(--dmr-btn-cue, 0 0 0 0 transparent), 0 0 0 2px var(--dmr-surface), 0 0 0 4px var(--dmr-focus); }
.dmr-header .no-outline:not([tabindex="-1"]):focus-visible { box-shadow: var(--dmr-btn-cue, 0 0 0 0 transparent), 0 0 0 2px var(--dmr-header-bg),
  0 0 0 4px var(--dmr-header-focus); }
/* AG Grid: cell focus border and header focus shadow use --dmr-focus; cells add a 2px inset ring that the row cannot clip. */
.nicegui-aggrid { --ag-range-selection-border-color: var(--dmr-focus); --ag-focus-shadow: 0 0 0 2px var(--dmr-focus); }
.nicegui-aggrid .ag-cell.ag-cell-focus:focus-visible { outline: 2px solid var(--dmr-focus); outline-offset: -2px; }
.ag-row.dmr-row-danger { background-color: var(--dmr-row-danger-bg) !important; }
.ag-row.dmr-row-warn { background-color: var(--dmr-row-warn-bg) !important; }
/* Risk rows keep the whole-row tint and add a left bar in the pinned (left) part of the row: danger 6px, warn 3px. */
.ag-pinned-left-cols-container .ag-row.dmr-row-danger { box-shadow: inset 6px 0 0 var(--dmr-row-danger-bar); }
.ag-pinned-left-cols-container .ag-row.dmr-row-warn { box-shadow: inset 3px 0 0 var(--dmr-row-warn-bar); }
@media (forced-colors: active) {
  .ag-pinned-left-cols-container .ag-row.dmr-row-danger { border-left: 6px solid var(--dmr-row-danger-bar); }
  .ag-pinned-left-cols-container .ag-row.dmr-row-warn { border-left: 3px solid var(--dmr-row-warn-bar); }
}
/* Kernel lost: data areas in the page body keep their last data but get the same hatch on each row / chart surface,
   and a 2px dashed outline on the table or chart container. No overlay layer, nothing blocks clicks, no text changes. */
.dmr-lost .ag-row, .dmr-lost .q-table tbody tr, .dmr-lost .dmr-chart-surface {
            background-image: repeating-linear-gradient(135deg, var(--dmr-stale-hatch) 0 2px, transparent 2px 8px); }
.dmr-lost .nicegui-aggrid, .dmr-lost .q-table__container, .dmr-lost .dmr-chart-surface { outline: 2px dashed var(--dmr-border-strong); outline-offset: 0; }
/* Reduced motion: no transitions or animations anywhere (Quasar ripples and dialog fades, the loading pulse, skeletons). */
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { transition: none !important; animation: none !important; }
}
/* Forced colours drop box-shadows and background images, so every cue drawn as an inset shadow becomes a border of the
   same width: current nav item 3px left bar, danger button 3px bottom bar, secondary-danger 2px frame, warn button 4px
   left bar, selected option 2px frame with a 4px bottom, current segmented option 2px bottom. */
@media (forced-colors: active) {
  .dmr-nav-active { border-left: 3px solid; }
  .q-btn.dmr-nav-toggle-open { border-bottom: 3px solid; }
  .q-btn.dmr-btn-danger.bg-dmr-danger { border-bottom: 3px solid; }
  .dmr-seg .q-btn.dmr-seg-current { border-bottom: 2px solid; }
  .q-btn.dmr-btn-danger.q-btn--outline { border: 2px solid; }
  .q-btn.dmr-btn-warn { border-left: 4px solid; }
  .q-btn.dmr-selected, .q-btn.dmr-selected.dmr-btn-danger { border: 2px solid; border-bottom-width: 4px; }
  .dmr-kpi, .dmr-panel { border-left-width: 3px; }
}
/* P-91 connection-lost overlay: NiceGUI's own #popup, shown while the browser socket is down. Shown, it covers the whole
   viewport at once, takes every pointer event so nothing underneath can be clicked, dims the page with a scrim and centres
   NiceGUI's two lines on a solid card. Hidden, it is invisible and lets every click through. */
body #popup.nicegui-error-popup { inset: 0; margin: 0; padding: var(--dmr-space-6); border: 0; border-radius: 0; box-shadow: none;
  flex-direction: column; align-items: center; gap: 0; background-color: var(--dmr-scrim);
  color: var(--dmr-text); transition: none; pointer-events: none; }
body #popup.nicegui-error-popup[aria-hidden="false"] { opacity: 1; visibility: visible; pointer-events: auto; transition-delay: 0s; cursor: wait; }
body #popup.nicegui-error-popup[aria-hidden="true"] { opacity: 0; visibility: hidden; pointer-events: none; }
body #popup.nicegui-error-popup > span { box-sizing: border-box; width: min(520px, 100%); padding: var(--dmr-space-2) 3em;
  background-color: var(--dmr-surface); border: 1px solid var(--dmr-border-strong); text-align: center;
  font-size: var(--dmr-fs-section); line-height: 24px; color: var(--dmr-text); }
body #popup.nicegui-error-popup > span:first-child { position: relative; margin-top: auto; border-bottom: 0; padding-top: var(--dmr-space-6);
  border-radius: var(--dmr-radius-l) var(--dmr-radius-l) 0 0; color: var(--dmr-danger-text); font-weight: 700; }
body #popup.nicegui-error-popup > span:last-child { margin-bottom: auto; border-top: 0; padding-bottom: var(--dmr-space-6);
  border-radius: 0 0 var(--dmr-radius-l) var(--dmr-radius-l); }
/* Buttons (primary and danger levels only): Quasar's leading icon at 18px (16px on dense buttons). */
.q-btn.dmr-btn-icon .q-icon.on-left { font-size: 18px; margin-right: 6px; }
.q-btn.dmr-btn-icon.q-btn--dense .q-icon.on-left { font-size: 16px; margin-right: var(--dmr-space-2); }
/* Dialog result line: the label and its icon share one grid cell; the icon sits inside the tone panel, right of the left
   bar, and the toned text moves 34px right to make room. Neutral or empty lines show no icon. */
.dmr-result-line { display: grid; grid-template-columns: minmax(0, 1fr); align-self: stretch; }
.dmr-result-line > .dmr-msg, .dmr-result-line > .dmr-result-icon { grid-row: 1; grid-column: 1; }
.dmr-result-line > .dmr-result-icon { justify-self: start; align-self: start; margin: 5px 0 0 12px; font-size: 16px; pointer-events: none; }
.dmr-result-line:has(> .dmr-msg:empty) > .dmr-result-icon { display: none; }
.dmr-result-line > .dmr-msg.dmr-result-ok:not(:empty), .dmr-result-line > .dmr-msg.dmr-result-refused:not(:empty),
.dmr-result-line > .dmr-msg.dmr-result-unknown:not(:empty) { padding-left: 34px; }
.dmr-result-icon.dmr-result-icon-ok { color: var(--dmr-tone-ok-fg); }
.dmr-result-icon.dmr-result-icon-refused { color: var(--dmr-tone-danger-fg); }
.dmr-result-icon.dmr-result-icon-unknown { color: var(--dmr-tone-unknown-fg); }
.dmr-result-line:has(> .dmr-msg.dmr-refusal) > .dmr-result-icon { color: var(--dmr-danger-text); }
/* Loading table slot: a 16px spinner (aria-hidden; the "loading" text stays) inside the dashed loading panel. */
.dmr-loading-slot { position: relative; align-self: stretch; }
.dmr-loading-slot > .dmr-empty.dmr-loading { padding-left: 38px; }
.dmr-loading-slot > .dmr-loading-spinner { position: absolute; left: 14px; top: 15px; color: var(--dmr-text-2); }
@media (prefers-reduced-motion: reduce) { .dmr-loading-spinner .path { stroke-dasharray: 90, 150; stroke-dashoffset: -35; } }
/* "View all" next to the overview's recent-alerts title: 13px action-text link with an underline. */
.dmr-main .nicegui-column > .dmr-section-head { margin-top: var(--dmr-space-2); }
.dmr-more-link { font-size: var(--dmr-fs-hint); line-height: 18px; color: var(--dmr-action-text); text-decoration: underline; text-underline-offset: 2px; }
/* Oplog focus point (arriving from "view all"): an empty tabindex=-1 autofocus span, a zero-width inline block one line tall. */
.dmr-focus-target { display: inline-block; width: 0; height: 1em; vertical-align: top; }
/* G5 fix (WCAG 1.4.11): off-state toggle track uses the opaque border-strong token, >= 3:1 in both themes. */
.q-toggle__inner--falsy .q-toggle__track { opacity: 1; background: var(--dmr-border-strong); }
/* Plan 6 (WCAG 1.4.11): the thumb overhangs its track, so its own edge meets the page. Off: Quasar's white thumb gets a 1px
   border-strong ring (the ring, not the white fill, meets a light page; in dark the white fill itself contrasts). On: the
   track turns opaque (brand) and the thumb takes the surface colour ringed in the track colour, so thumb vs track and
   track vs page are both the brand-vs-surface contrast. */
.q-toggle__thumb:after { box-shadow: 0 0 0 1px var(--dmr-border-strong); }
.q-toggle__inner--truthy .q-toggle__track { opacity: 1; }
.q-toggle__inner--truthy .q-toggle__thumb:after { background-color: var(--dmr-surface); box-shadow: 0 0 0 1px currentColor; }

/* ===================================================================== login page (two columns, one below 900px) */
.dmr-login-page { display: flex; flex-direction: column; align-self: stretch; min-height: 100vh; min-height: 100dvh; background: var(--dmr-bg); }
.dmr-login-alerts { position: sticky; top: 0; z-index: 5; }
.dmr-login-shell { display: grid; grid-template-columns: minmax(400px, 46fr) minmax(0, 54fr); flex: 1 1 auto; min-height: 0; }
.dmr-login-brand { position: relative; display: flex; flex-direction: column; gap: 18px; padding: 48px 56px 40px; overflow: hidden; color: #e9ebfb;
  background-color: #151a3b;
  background-image: linear-gradient(rgba(255,255,255,.035) 1px, transparent 1px), linear-gradient(90deg, rgba(255,255,255,.035) 1px, transparent 1px),
    radial-gradient(900px 520px at 0% 0%, rgba(99,102,241,.55), transparent 62%), radial-gradient(700px 480px at 100% 100%, rgba(14,147,132,.28), transparent 60%),
    linear-gradient(160deg, #1e1b4b 0%, #172042 55%, #0b1220 100%);
  background-size: 32px 32px, 32px 32px, auto, auto, auto; }
.dmr-login-brand__top { display: flex; align-items: center; gap: 12px; }
.dmr-brand-mark.dmr-brand-mark--lg { width: 40px; height: 40px; border-radius: 11px; box-shadow: inset 0 0 0 1px rgba(255,255,255,.2), 0 6px 16px rgba(0,0,0,.35); }
.dmr-brand-mark--lg .dmr-brand-mark__icon { font-size: 24px; }
.dmr-login-brand__name { font-size: 18px; font-weight: 700; letter-spacing: .3px; color: #ffffff; }
.dmr-login-brand__tagline { margin-top: 40px; max-width: 460px; font-size: 30px; line-height: 38px; font-weight: 700; letter-spacing: -.3px; color: #ffffff; }
.dmr-login-brand__intro { max-width: 440px; font-size: 15px; line-height: 24px; color: #c7cbea; }
.dmr-login-brand .dmr-env .dmr-banner-warn { background: #fef0c7; color: #7a2e0e; border-color: #f79009; }
.dmr-login-brand .dmr-env .dmr-banner-danger { background: #d92d20; color: #ffffff; border-color: #fda29b; }
.dmr-login-features { display: flex; flex-direction: column; gap: 14px; margin: 8px 0 0; padding: 0; list-style: none; }
.dmr-login-feature { display: flex; align-items: center; gap: 12px; font-size: 14px; line-height: 20px; color: #dfe2f7; }
.dmr-login-feature__icon { flex: 0 0 auto; padding: 7px; font-size: 18px; border-radius: 9px; color: #c7d2fe; background: rgba(255,255,255,.08); box-shadow: inset 0 0 0 1px rgba(255,255,255,.1); }
.dmr-login-brand__foot { margin-top: auto; padding-top: 24px; font-size: 12px; line-height: 18px; color: #a3a9d6; }
.dmr-login-main { display: flex; flex-direction: column; align-items: center; gap: 16px; min-width: 0; padding: 20px 32px 40px; }
.dmr-login-toolbar { display: flex; align-self: stretch; flex-direction: row-reverse; }
.dmr-login { width: min(420px, 92vw); }
.dmr-login.dmr-login-card { width: min(400px, 100%); margin: auto 0; padding: 32px 32px 28px; background: var(--dmr-surface);
  border: 1px solid var(--dmr-border); border-radius: 14px; box-shadow: var(--dmr-elev-2); }
.dmr-title.dmr-login-title { font-size: var(--dmr-fs-page-title); line-height: 28px; font-weight: 700; margin-right: 0; color: var(--dmr-text); }
.dmr-login-sub { margin-top: -8px; font-size: var(--dmr-fs-hint); line-height: 18px; color: var(--dmr-text-2); }
.dmr-login-notice:empty { display: none; }
.dmr-login-notice:not(:empty) { padding: 8px 12px; border-radius: var(--dmr-radius-m); background: var(--dmr-tone-info-bg); color: var(--dmr-tone-info-fg); }
.dmr-login-error { color: var(--dmr-danger-text); font-size: 14px; min-height: 20px; }
.q-btn.dmr-login-submit { min-height: 40px; font-size: 15px; border-radius: 8px; }
.dmr-login-alerts .dmr-banner { padding-left: 20px; padding-right: 20px; }

/* ===================================================================== breakpoints (one set, all in this style tag) */
@media (max-width: 1439.98px) {
  .dmr-seat-pill { display: none; }
}
@media (min-width: 1024px) and (max-width: 1279.98px) {
  .dmr-theme-switch .q-btn.dmr-theme-btn .q-icon.on-left { margin-right: 0; }
  .dmr-theme-switch .q-btn.dmr-theme-btn .q-btn__content > .block { position: absolute; width: 1px; height: 1px; overflow: hidden;
                                                                     clip-path: inset(50%); white-space: nowrap; }
}
@media (min-width: 1280px) {
  .dmr-theme-switch .q-btn.dmr-theme-btn .q-icon.on-left { margin-right: 0; }
  .dmr-theme-switch .q-btn.dmr-theme-btn .q-btn__content > .block { position: absolute; width: 1px; height: 1px; overflow: hidden;
                                                                     clip-path: inset(50%); white-space: nowrap; }
}
/* 1024-1279: the sidebar folds into a 64px icon rail (names stay accessible names, the native title names each icon on hover);
   group labels are only visually hidden and groups are split by hairlines; the account summary leaves the top bar, the
   environment badge text may wrap inside a 200px badge and sign-out shows its icon only (the text stays its accessible
   name, the title repeats it on hover), so the longer English labels still share one row at 1024. */
@media (min-width: 1024px) and (max-width: 1279.98px) {
  :root { --dmr-gutter: 20px; }
  .dmr-navbar { width: var(--dmr-rail-w); padding: 12px 10px 24px; gap: 10px; }
  .dmr-nav-group-label { position: absolute; width: 1px; height: 1px; padding: 0; overflow: hidden; clip-path: inset(50%); }
  .dmr-nav-group + .dmr-nav-group { padding-top: 10px; border-top: 1px solid var(--dmr-header-border); }
  .dmr-nav { width: 44px; min-height: 40px; padding: 0 0 0 12px; gap: 24px; overflow: hidden; color: transparent !important; }
  .dmr-nav:hover, .dmr-nav-active, .dmr-nav-active:hover { color: transparent !important; }
  .dmr-nav > .dmr-nav-icon { font-size: 21px; }
  .dmr-main { margin-left: var(--dmr-rail-w); }
  .dmr-acct { display: none; }
  .dmr-env .dmr-banner { max-width: 200px; }
  .q-btn.dmr-logout .q-icon.on-left { margin-right: 0; }
  .q-btn.dmr-logout .q-btn__content > .block { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
  body:has(.dmr-navbar) { background: linear-gradient(90deg, var(--dmr-header-bg) 0 var(--dmr-rail-w), var(--dmr-header-border) var(--dmr-rail-w)
    calc(var(--dmr-rail-w) + 1px), var(--dmr-bg) calc(var(--dmr-rail-w) + 1px)); }
}
@media (max-width: 1279.98px) {
  .dmr-kpi-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@media (min-width: 1024px) {
  .dmr-topbar { flex-wrap: wrap; row-gap: 0; }
  .dmr-detail-grid { grid-template-columns: repeat(4, minmax(0, 1fr)); }
  .nicegui-column.dmr-cfg-item { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); grid-auto-flow: row dense;
                                 column-gap: var(--dmr-space-4); row-gap: var(--dmr-space-1); grid-auto-rows: min-content; }
  .dmr-cfg-item > .dmr-cfg-main { grid-column: 1; }
  .dmr-cfg-item > .dmr-cfg-side { grid-column: 2; }
  .dmr-cfg-item > .dmr-current + .dmr-cfg-side { grid-row: span 2; }
}
@media (min-width: 1280px) {
  .nicegui-column.dmr-cfg-list { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: var(--dmr-space-3); align-items: stretch; }
  .nicegui-column.dmr-dev-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); align-items: stretch; }
  .dmr-dev-grid > .dmr-card-bypass, .dmr-dev-grid > :not(.q-card) { grid-column: 1 / -1; }
}
/* Below 1024 the nav becomes a drawer behind the menu button (its accessible name is its text; the icon is aria-hidden):
   closed, the nav is display:none; open (.dmr-nav-open, toggled by the server with aria-expanded) it slides in under the
   header with a scrim over the page (click it, or press Esc anywhere in the drawer, to close). The top-bar settings (time zone,
   language, colours, theme, operator, sign out) fold into the same menu: they show as a second header row while open. */
@media (max-width: 1023.98px) {
  .q-btn.dmr-nav-toggle { display: inline-flex; }
  .q-btn.dmr-nav-toggle.dmr-nav-toggle-open { background: var(--dmr-header-active-bg); color: var(--dmr-brand-text); }
  .dmr-navbar { display: none; }
  .dmr-navbar.dmr-nav-open { display: flex; width: min(300px, 86vw); box-shadow: var(--dmr-elev-2); }
  .dmr-header:has(.dmr-navbar.dmr-nav-open) .dmr-nav-scrim { display: block; }
  .dmr-header:has(.dmr-navbar.dmr-nav-open) .dmr-topbar-tools { display: flex; }
  :root { --dmr-gutter: 16px; }
  body:has(.dmr-navbar) { background: var(--dmr-bg); }
  .dmr-main { margin-left: 0; padding-top: 16px; }
  .dmr-topbar { flex-wrap: wrap; padding: 3px 12px 0; gap: var(--dmr-space-2) var(--dmr-space-3); }
  .dmr-topbar-tools { display: none; flex: 1 0 100%; flex-wrap: wrap; gap: var(--dmr-space-3); padding: 8px 0 10px; border-top: 1px solid var(--dmr-header-border); }
  .dmr-acct { display: none; }
  .dmr-operator { margin-left: auto; }
  .dmr-banner { padding-left: var(--dmr-space-4); padding-right: var(--dmr-space-4); }
  .dmr-kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 899.98px) {
  .dmr-login-shell { grid-template-columns: minmax(0, 1fr); grid-template-rows: auto 1fr; }
  .dmr-login-brand { gap: 10px; padding: 18px 20px 20px; }
  .dmr-login-brand__tagline { margin-top: 6px; font-size: 18px; line-height: 26px; }
  .dmr-login-brand__intro, .dmr-login-features, .dmr-login-brand__foot { display: none; }
  .dmr-login-main { padding: 12px 16px 32px; }
  .dmr-login.dmr-login-card { margin: 8px 0 0; padding: 24px 20px 20px; }
}
/* Phones: the status strip stacks each group's title over its items and keeps only the items that need attention until a
   group is opened; groups with nothing to show fold to their title row; dialogs go full width. */
@media (max-width: 767.98px) {
  :root { --dmr-gutter: 12px; }
  .dmr-main { padding-top: 16px; }
  .dmr-topbar .dmr-title { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
  .dmr-theme-switch .q-btn.dmr-theme-btn .q-icon.on-left { margin-right: 0; }
  .dmr-theme-switch .q-btn.dmr-theme-btn .q-btn__content > .block { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
  .dmr-operator { padding-left: var(--dmr-space-3); }
  .q-btn.dmr-nav-toggle .q-btn__content > .block { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
  .q-btn.dmr-nav-toggle .q-icon.on-left { margin-right: 0; }
  .dmr-chips { grid-template-columns: minmax(0, 1fr); }
  .dmr-chip-group { grid-template-columns: minmax(0, 1fr); }
  .dmr-chip-group-title { border-right: 0; min-height: 36px; }
  .dmr-chips:not(.dmr-stale) .dmr-chip-group:not(.dmr-chip-group-open) .dmr-chip:not(.dmr-chip-attn) { display: none; }
  .dmr-chips:not(.dmr-stale) .dmr-chip-group:not(.dmr-chip-group-account):not(.dmr-chip-group-open):not(:has(.dmr-chip-attn)) > .dmr-chip-group-cards { display: none; }
  .dmr-chip-group-full .q-btn.dmr-chip-toggle { visibility: visible; }
  .dmr-chips.dmr-stale .q-btn.dmr-chip-toggle { visibility: hidden; }
  .dmr-dialog, .dmr-dialog.dmr-dialog-wide { min-width: 100%; max-width: 100%; padding: 16px; border-radius: 12px 12px 0 0; }
  .dmr-dl { grid-template-columns: minmax(0, 1fr); }
  .dmr-page-head__side { margin-left: 0; }
  .dmr-empty-state { padding: 28px 16px; }
  .dmr-rowops .dmr-rowop-name { min-width: 0; }
}
"""

from dmr_console.components import styles as _styles  # noqa: E402 - 页面样式片段接在主题 CSS 后面（v3 W2）

STYLE_TAG = f"<style>{CSS}{_styles.page_css()}</style>"


def tone_class(tone: str) -> str:
    return f"dmr-tone-{tone if tone in TONES else 'unknown'}"


def tone_icon(tone: str) -> str:
    """状态卡色调对应的图标连字名（P-93）；不认识的色调按 unknown。"""
    return TONE_ICONS[tone if tone in TONES else "unknown"]


def with_icon(button, name: str):
    """给按钮加一个前置图标（P-93）：只加 Quasar 的 icon 属性与外观类，按钮文字、标记、事件都不变。"""
    button.props(f"icon={name}").classes("dmr-btn-icon")
    return button

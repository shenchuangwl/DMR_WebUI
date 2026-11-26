"""AG Grid 的选项（纯函数，不碰 NiceGUI）。

带 ``:`` 前缀的键，NiceGUI 会把它的值当 JS 在浏览器里执行：这里的 JS 全是常量，**绝不拼进任何内核数据**；
单元格一律按文本渲染（不用 cellRenderer/html_columns），所以内核给的文字再怪也不会被当成 HTML。

国际化（v3）：列头在定义处用 ``N_`` 标记源文，建选项时（``_options``、``position_columns``）按当前语言换成译文，
模块常量本身不变；AG Grid 自带的界面文字由 ``localeText`` 按当前语言给出（见 ``GRID_LOCALE_TEXT``）。
"""
from __future__ import annotations

import json
import math
import unicodedata
from typing import Any, Iterable

from dmr_console.analytics import shown_sign
from dmr_console.i18n import EN_US, N_, current_locale, tr

GET_ROW_CLASS_JS = "params => (params.data && params.data.row_class) || ''"
PNL_CELL_CLASS_JS = "params => params.data && params.data.pnl_sign > 0 ? 'dmr-pos' : (params.data && params.data.pnl_sign < 0 ? 'dmr-neg' : '')"
# 状态文字格（「无保护」、告警「严重」「警告」）：在原类后追加 dmr-status-*，原类保留；颜色与字重由 theme.py 的状态类给出，
# 不再借用负盈亏色（负盈亏仍只用 dmr-neg）
DANGER_CELL_CLASS_JS = "params => params.data && params.data.danger ? 'dmr-neg dmr-status-danger' : ''"
def _numeric_comparator_js(field: str) -> str:
    return f"(a, b, nodeA, nodeB) => nodeA.data.{field} - nodeB.data.{field}"  # field 只来自本文件的常量


TONE_CELL_CLASS_JS = ("params => params.data && params.data.tone === 'danger' ? 'dmr-neg dmr-status-danger' : "
                      "(params.data && params.data.tone === 'warn' ? 'dmr-warn-text dmr-status-warn' : '')")


def _shown_sign_class_js(field: str) -> str:
    """按行里预先算好的「显示值正负」字段着色（字段名只来自本文件的常量）。"""
    return f"params => params.data && params.data.{field} > 0 ? 'dmr-pos' : (params.data && params.data.{field} < 0 ? 'dmr-neg' : '')"


# 逐笔与统计分组表的盈亏列（v3，P-18b、P-18c）：毛盈亏、净盈亏各按自己显示值（两位小数）的正负着色，显示为 0.00 时不着色。
# 显示值的正负在建选项时由 analytics.shown_sign 按单元格文字算好放进行里（不改动传入的行），JS 只读这两个整数字段。
GROSS_SIGN_FIELD = "gross_shown_sign"
NET_SIGN_FIELD = "net_shown_sign"
GROSS_SIGN_CLASS_JS = _shown_sign_class_js(GROSS_SIGN_FIELD)
NET_SIGN_CLASS_JS = _shown_sign_class_js(NET_SIGN_FIELD)
KERNEL_TEXT_CLASS = "dmr-kernel-text"  # 内核自由文本的单元格（入场原因）：英文界面下保持原文，供扫描与样式识别

# 逐笔与统计分组表的列宽随表头语言放宽（v3）：中文表头都比现宽短，列宽不变；英文较长的表头把列放宽到放得下，不出省略号。
HEADER_PAD_PX = 36  # 表头左右内边距与排序箭头（与下面列宽注释同一口径：表头文字 + 36px）
STATS_KEY_WIDTH = 230  # 统计分组表首列（固定在左）的最小宽度：中文分组名都放得下
STATS_KEY_MAX = 340
PHONE_BELOW_PX = 768
STATS_KEY_PHONE_WIDTH = 148  # 手机上首列收窄，给数值列留出地方（完整分组名可悬停查看）


def text_px(text: str, *, per_char: float = 7.6) -> float:
    """按表格字号估的文字宽（像素）：全角字 13，其余 ``per_char``。只用来定列宽，不追求精确。"""
    return sum(13.0 if unicodedata.east_asian_width(ch) in ("W", "F") else per_char for ch in text)


def _fit_header(column: dict[str, Any], *, wrap: bool = False) -> dict[str, Any]:
    """列宽（与 minWidth）至少放得下当前语言的表头；``wrap`` 时表头可换行，只要放得下最长的一个词。返回副本。"""
    header = tr(column["headerName"])
    words = header.split() if wrap else [header]
    need = max((math.ceil(text_px(word)) for word in words), default=0) + HEADER_PAD_PX
    out = dict(column)
    if need > out.get("width", 0):
        out["width"] = need
        if "minWidth" in out:
            out["minWidth"] = need
    return out


def _col(field: str, header: str, width: int, **extra: Any) -> dict[str, Any]:
    return {"field": field, "headerName": header, "width": width, **extra}


def _localized(columns: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """列定义的副本，列头换成当前语言（中文下与源文相同）。不改动传入的列（模块常量保持源文）。"""
    return [{**column, "headerName": tr(column["headerName"])} if isinstance(column.get("headerName"), str) else dict(column)
            for column in columns]


# AG Grid 自带的界面文字（localeText）：只给本控制台的表格配置下会出现的键。浏览器实测（v2 与候选控制台对照）出现的三个：
# 可排序列头获得焦点时的读屏提示（ariaSortableColumn）、悬停提示框的可访问名称（ariaLabelTooltip）、读屏通告区里的
# 「无行」文字（noRowsToShow，同页有两张表时出现）。「加载中」遮罩（loadingOoo）目前不出现（表格位只在有行时才建表），
# 按 plan §4 一并给出。没开筛选、分页、选择、编辑与列菜单（社区版新列菜单不在列头出现），那些键不列。
# 中文界面下换成中文（v3 的一处有意可见变化，见 evidence/V3/W1-A/visible-changes.md），英文界面下用目录里的英文。
GRID_LOCALE_TEXT = {
    "noRowsToShow": N_("暂无数据"),
    "loadingOoo": N_("加载中…"),
    "ariaSortableColumn": N_("按回车键排序"),
    "ariaLabelTooltip": N_("提示框"),
}


def grid_locale_text() -> dict[str, str]:
    """当前语言的 AG Grid ``localeText``（每次新建，调用方可以随意改）。"""
    return {key: tr(text) for key, text in GRID_LOCALE_TEXT.items()}


# 数值列右对齐（AG Grid 内置列类型，表头与单元格都靠右）。自带 :cellClass 的盈亏列：列类型给的 cellClass 会被列自己的
# cellClass 覆盖，所以改用常量 cellStyle 加内置的右对齐表头类。只是对齐，不碰列集合、字段、表头文字与顺序。
RIGHT: dict[str, Any] = {"type": "rightAligned"}
RIGHT_KEEP_CELL_CLASS: dict[str, Any] = {"cellStyle": {"textAlign": "right"}, "headerClass": "ag-right-aligned-header"}


# P-25 窄屏列优先级：视口宽 <1280px 时隐藏低优先级列；≥1280px 时与原来完全相同（全部列显示）。只切显隐——列集合、字段、
# 表头文字与先后都不变，视口变宽后隐藏的列原位回来。初始状态由列定义里的常量 ":hide" 给出（建表时按视口宽求值，不先画后藏；
# 表格每次整体重建都重新求值），之后视口宽度跨过 1280 时由表格级 ":onGridSizeChanged" 切换。JS 里的字段名只来自本文件的常量。
# 风险相关列永不隐藏（K-47、REQ-DENS-09）：合约、方向、状态、数量、浮动盈亏、强平价、保护、止损价、本地与交易所数量、未确认订单、
# 平仓中；待确认与外部表的待确认原因、交易所止损类条件单、标记；逐笔表的毛盈亏、手续费、资金费、净盈亏、入场原因、出场原因（K-36）。
NARROW_BELOW_PX = 1280
NARROW_HIDE_JS = f"window.innerWidth < {NARROW_BELOW_PX}"
NEVER_HIDDEN_FIELDS = frozenset({
    "symbol", "side", "status", "qty", "pnl", "liquidation", "protection", "stop", "consistent", "unconfirmed", "closing",
    "pending_reason", "exchange_stop", "flags", "gross", "fees", "funding", "net", "entry_reason", "exit_reason",
})


def _low(column: dict[str, Any]) -> dict[str, Any]:
    """低优先级列：窄屏（视口宽 <1280px）时隐藏。"""
    return {**column, ":hide": NARROW_HIDE_JS}


def _narrow_toggle_js(fields: list[str]) -> str:
    return f"params => params.api.setColumnsVisible({json.dumps(fields)}, !({NARROW_HIDE_JS}))"  # fields 只来自本文件的常量


def _fill(width: int) -> dict[str, Any]:
    """列至少保持现宽，表格比列宽合计更宽时由这一列吃掉余下的宽度（不再右侧留白）。"""
    return {"flex": 1, "minWidth": width}


# v3（W2-G3，遗留 #9）：窄屏（视口宽 <1280px，与 P-25 同一断点）压缩列宽、首列固定，减少表内横向滚动。只动宽度与固定列，
# 列集合、字段、表头文字与先后都不变；≥1280px 时与 v2 相同（"width" 仍是宽屏的值，也是脚本求值失败时的回退）。
# 「:width」「:minWidth」「:pinned」与 P-25 的「:hide」一样是本文件的常量 JS，建表时按视口宽求值（表格每次整体重建都重新求值）。
def _narrow(column: dict[str, Any], width: int) -> dict[str, Any]:
    """窄屏时列宽改为 ``width``（宽屏仍是列定义里的 width）。"""
    return {**column, ":width": f"{NARROW_HIDE_JS} ? {int(width)} : {int(column['width'])}"}


def _narrow_fill(column: dict[str, Any], min_width: int) -> dict[str, Any]:
    """吃掉余宽的列（``_fill``）：窄屏时最小宽度改为 ``min_width``。"""
    return {**column, ":minWidth": f"{NARROW_HIDE_JS} ? {int(min_width)} : {int(column['minWidth'])}"}


def _pin_narrow(column: dict[str, Any]) -> dict[str, Any]:
    """窄屏时固定在左侧（表格横向滚动时首列不动）；宽屏不固定，与 v2 相同。"""
    return {**column, ":pinned": f"{NARROW_HIDE_JS} ? 'left' : null"}


def _wrap(column: dict[str, Any]) -> dict[str, Any]:
    """长文字换行（遗留 #7）：单元格自动换行、行高随内容，悬停提示给出全文。只是显示方式，单元格文字不变。"""
    return {**column, "wrapText": True, "autoHeight": True, "tooltipField": column["field"]}


def _tip(column: dict[str, Any]) -> dict[str, Any]:
    """放不下时悬停给出全文（内核给的长数值、长代码）：只是显示方式，单元格文字不变。"""
    return {**column, "tooltipField": column["field"]}


# 英文界面放宽的列（v3，W2-G3）：英文的界面取值（状态、归属、保护、出场规则、杠杆、待确认原因、推送结果）比中文长，按英文
# 最长的取值（如「Strategy rules (no reversal)」「Notional outside the allowed range」「10x Isolated」）放宽到这些宽度
# （宽屏、窄屏相同；只放宽不收窄）。中文下列定义原样不动。字段 → 宽度（px）。
EN_WIDTHS_REGISTERED = {"status": 96, "ownership": 88, "protection": 136, "exit": 184, "leverage": 104}
EN_WIDTHS_PENDING = {"status": 144, "pending_reason": 216, "leverage": 104}
EN_WIDTHS_ALERTS = {"delivered": 112}
# 本组三页的表格列头放不下时换行（行高随列头），不再被省略号截断；中文列头本来放得下，不受影响
HEADER_WRAP = {"wrapHeaderText": True, "autoHeaderHeight": True}


def locale_widths(columns: Iterable[dict[str, Any]], widths: dict[str, int]) -> list[dict[str, Any]]:
    """英文界面下按 ``widths`` 放宽列（去掉窄屏收窄，宽屏、窄屏都用放宽后的宽度）；中文下原样返回。"""
    columns = list(columns)
    if current_locale() != EN_US or not widths:
        return columns
    out = []
    for column in columns:
        want = widths.get(column["field"])
        if want is not None and want > column["width"]:
            column = {key: value for key, value in column.items() if key != ":width"}
            column["width"] = int(want)
        out.append(column)
    return out


def _wrapped_headers(options: dict[str, Any]) -> dict[str, Any]:
    """本组表格的选项：列头放不下时换行（``HEADER_WRAP``），其他选项不变。"""
    options["defaultColDef"] = {**options["defaultColDef"], **HEADER_WRAP}
    return options


# 承载内核原文的单元格加这个类（与页面上内核原文元素相同，见 docs/国际化规范.md）：纯标记，不改外观
KERNEL_TEXT_CLASS = "dmr-kernel-text"

# 列宽（只改 width，列集合与顺序不变）：表格 13px 字、单元格左右各 8px。数值列 = 等宽数字最多位数的宽度（每位约 7.3px）+ 16px；
# 文字列按实测内容给足；表头留出排序后箭头的 20px（表头文字 + 36px）。1440 宽下登记仓表「合约」到「止损价」11 列共 1284px，
# 止损价连同「K 线不足以计算 ATR…」说明完整可见；逐笔表「合约」到「净盈亏」14 列共 1364px。更宽的内容仍在表内横向滚动。
_SYMBOL = _col("symbol", N_("合约"), 120, pinned="left")
_SIDE = _col("side", N_("方向"), 76)
_STATUS = _col("status", N_("状态"), 72)
_OWNERSHIP = _col("ownership", N_("归属"), 64)
_QTY = _col("qty", N_("数量"), 96, **RIGHT)
_AVG = _col("avg_price", N_("开仓均价"), 104, **RIGHT)
_MARK = _col("mark_price", N_("标记价"), 128, **RIGHT)
_PNL = _col("pnl", N_("浮动盈亏"), 96, **{":cellClass": PNL_CELL_CLASS_JS}, **RIGHT_KEEP_CELL_CLASS)
_LIQ = _col("liquidation", N_("强平价"), 104, **RIGHT)
_PROTECTION = _col("protection", N_("保护"), 80, **{":cellClass": DANGER_CELL_CLASS_JS})
_STOP = _col("stop", N_("止损价"), 344, cellClass=KERNEL_TEXT_CLASS)  # 止损价后面的说明是内核原文
_EXIT = _col("exit", N_("出场规则"), 136)
_CONSISTENT = _col("consistent", N_("本地与交易所数量"), 180)
_UNCONFIRMED = _col("unconfirmed", N_("未确认订单"), 104)
_CLOSING = _col("closing", N_("平仓中"), 80)
_OPENED = _col("opened", N_("开仓时间"), 192)
_LEVERAGE = _col("leverage", N_("杠杆"), 80, **RIGHT)

# 持仓三张表的窄屏宽度（v3，遗留 #9）。1024 宽（表格可见约 918px）下登记仓表从「合约」到「保护」的 10 列共 852px，风险列
# 「保护」不再需要横向滚动；止损价与「本地与交易所数量」换行显示全文（遗留 #7：无保护行的长失败原因不再被截断）。
# 合约、方向、状态、归属、未确认订单的宽度已是表头文字的下限，不再压缩。
_P_SYMBOL = _narrow(_SYMBOL, 112)
_P_QTY = _tip(_narrow(_QTY, 84))
_P_AVG = _tip(_narrow(_AVG, 92))  # 内核给的开仓均价可能有很多位小数：放不下时悬停看全文
_P_MARK = _tip(_narrow(_MARK, 96))
_P_PNL = _narrow(_PNL, 88)
_P_LIQ = _tip(_narrow(_LIQ, 92))
_P_CONSISTENT = _wrap(_narrow(_CONSISTENT, 140))

# 登记仓窄屏隐藏：出场规则、开仓时间、杠杆（P-25）
REGISTERED_COLUMNS = [_P_SYMBOL, _SIDE, _STATUS, _OWNERSHIP, _P_QTY, _P_AVG, _P_MARK, _P_PNL, _P_LIQ, _narrow(_PROTECTION, 76),
                      _wrap(_narrow(_STOP, 200)), _low(_EXIT), _P_CONSISTENT, _UNCONFIRMED, _narrow(_CLOSING, 76), _low(_OPENED),
                      _low(_LEVERAGE)]
# 待确认与外部：另外显示「交易所侧有没有止损类条件单」；它们没有系统保护/出场规则，所以不放那两列
# 外部仓的状态是「外部（已忽略）」，状态列在这两张表里放宽（同一列，只是宽度不同）
# 窄屏隐藏：来源备注、开仓时间、杠杆（P-25）
PENDING_COLUMNS = [_P_SYMBOL, _SIDE, {**_STATUS, "width": 108}, _P_QTY, _P_AVG, _P_MARK, _P_PNL, _P_LIQ,
                   _narrow(_col("pending_reason", N_("待确认原因"), 164), 148), _col("exchange_stop", N_("交易所止损类条件单"), 156),
                   _low(_col("note", N_("来源备注"), 216, cellClass=KERNEL_TEXT_CLASS)), _col("flags", N_("标记"), 130),
                   _P_CONSISTENT, _UNCONFIRMED, _low(_OPENED), _low(_LEVERAGE)]
EXTERNAL_COLUMNS = [c for c in PENDING_COLUMNS if c["field"] != "pending_reason"]


def position_columns(group_key: str) -> list[dict[str, Any]]:
    table = {"pending": PENDING_COLUMNS, "external": EXTERNAL_COLUMNS}.get(group_key, REGISTERED_COLUMNS)
    return _localized(table)


def row_class_for(row: dict[str, Any]) -> str:
    if row.get("danger"):
        return "dmr-row-danger"
    if row.get("warn"):
        return "dmr-row-warn"
    return ""


def _options(columns: list[dict[str, Any]], rows: list[dict[str, Any]]) -> dict[str, Any]:
    options = {
        "columnDefs": _localized(columns),
        "rowData": rows,
        "defaultColDef": {"sortable": True, "resizable": True},
        "domLayout": "autoHeight",
        "suppressFieldDotNotation": True,
        "enableCellTextSelection": True,
        "animateRows": False,
        "tooltipShowDelay": 300,
        ":getRowClass": GET_ROW_CLASS_JS,
        "localeText": grid_locale_text(),
    }
    low = [c["field"] for c in columns if ":hide" in c]
    if low:  # 只有带窄屏隐藏列的表（持仓三张、逐笔交易）才有；其他表的选项与原来相同
        options[":onGridSizeChanged"] = _narrow_toggle_js(low)
    return options


def position_grid_options(group_key: str, rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    prepared = [{**row, "row_class": row_class_for(row)} for row in rows]
    widths = EN_WIDTHS_PENDING if group_key in ("pending", "external") else EN_WIDTHS_REGISTERED
    return _wrapped_headers(_options(locale_widths(position_columns(group_key), widths), prepared))


def oplog_grid_options(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    # v3 窄屏（<1280px）：编号固定在左侧、各列收窄；操作、对象、结果与前后 JSON 是内核原文。
    # 放不下的长代码（操作、对象、请求编号）悬停给出全文（与前后 JSON 相同的做法），单元格文字不变。
    columns = [
        _pin_narrow(_narrow(_col("id", N_("编号"), 85, **RIGHT), 72)),
        _narrow(_col("time", N_("时间"), 190), 156),
        _narrow(_col("operator", N_("操作人"), 110), 92),
        _narrow(_col("action", N_("操作"), 170, cellClass=KERNEL_TEXT_CLASS, tooltipField="action"), 150),
        _narrow(_col("target", N_("对象"), 170, cellClass=KERNEL_TEXT_CLASS, tooltipField="target"), 150),
        _narrow(_col("result", N_("结果"), 110, cellClass=KERNEL_TEXT_CLASS), 96),
        _narrow(_col("request_id", N_("请求编号"), 180, tooltipField="request_id"), 140),
        # 紧凑 JSON 用等宽字体（只换字体族，字号仍是表格的 13px）
        _narrow(_col("before", N_("操作前"), 260, tooltipField="before_full", cellClass=["dmr-mono", KERNEL_TEXT_CLASS]), 220),
        _narrow(_col("after", N_("操作后"), 260, tooltipField="after_full", cellClass=["dmr-mono", KERNEL_TEXT_CLASS]), 220),
    ]
    return _wrapped_headers(_options(columns, list(rows)))


def alert_grid_options(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    # v3 窄屏（<1280px）：时间固定在左侧、各列收窄，1024 宽下五列不再需要横向滚动；内容是内核原文，换行显示全文
    # （不再被省略号截断；悬停同样给出全文）
    columns = [
        _pin_narrow(_narrow(_col("time", N_("时间"), 190), 156)),
        _narrow(_col("level", N_("级别"), 90, **{":cellClass": TONE_CELL_CLASS_JS}), 72),
        _narrow(_col("kind", N_("类型"), 170, tooltipField="kind"), 160),
        _wrap(_narrow_fill(_col("message", N_("内容"), 520, cellClass=KERNEL_TEXT_CLASS, **_fill(520)), 360)),
        _narrow(_col("delivered", N_("外部推送"), 100), 88),
    ]
    return _wrapped_headers(_options(locale_widths(columns, EN_WIDTHS_ALERTS), list(rows)))


def watchlist_grid_options(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    # v3（遗留 #7）：「分数」列放宽到 160px，内核给的 17 位分数完整可见；避让原因（内核原文）换行显示全文。
    # 窄屏（<1280px）各列收窄，1024 宽下六列不再需要横向滚动。
    columns = [
        _narrow(_col("symbol", N_("合约"), 150, pinned="left"), 120),
        _narrow(_col("side", N_("方向"), 100), 80),
        _col("score", N_("分数"), 160, **RIGHT),
        _narrow(_col("first_selected", N_("首次入选时间"), 190), 156),
        _narrow(_col("held", N_("是否已持仓"), 110), 104),
        _wrap(_narrow_fill(_col("avoid", N_("避让原因"), 420, cellClass=KERNEL_TEXT_CLASS, **_fill(420)), 240)),
    ]
    return _wrapped_headers(_options(columns, list(rows)))


def rejected_grid_options(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    # v3（遗留 #7）：长的拒收原因换行显示全文；窄屏时原始代码固定在左侧。两列都是内核原文。
    columns = [_pin_narrow(_narrow(_col("code", N_("原始代码"), 200, cellClass=KERNEL_TEXT_CLASS), 140)),
               _wrap(_narrow_fill(_col("reason", N_("被拒收的原因"), 520, cellClass=KERNEL_TEXT_CLASS, **_fill(520)), 280))]
    return _wrapped_headers(_options(columns, list(rows)))


def trade_grid_options(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    # 窄屏隐藏（P-25）：开仓时间、混合仓、模型、开仓均价、平仓均价、持仓时长；1024 宽下「平仓时间」到「净盈亏」一屏可见
    columns = [
        _low(_col("opened", N_("开仓时间"), 152)),
        _col("closed", N_("平仓时间"), 152),
        _SYMBOL,
        _SIDE,
        _OWNERSHIP,
        _low(_col("mixed", N_("混合仓"), 76)),
        _low(_col("model", N_("模型"), 68)),
        _col("qty", N_("数量"), 96, **RIGHT),
        # 开平均价是内核给的原样数字（成交均价可能有很多位小数）：列放宽到 128px，放不下时悬停看完整值（v3）
        _low(_col("open_avg", N_("开仓均价"), 128, tooltipField="open_avg", **RIGHT)),
        _low(_col("close_avg", N_("平仓均价"), 128, tooltipField="close_avg", **RIGHT)),
        _col("gross", N_("毛盈亏"), 96, **{":cellClass": GROSS_SIGN_CLASS_JS, ":comparator": _numeric_comparator_js("gross_num")}, **RIGHT_KEEP_CELL_CLASS),
        _col("fees", N_("手续费"), 80, **RIGHT),
        _col("funding", N_("资金费"), 80, **RIGHT),
        _col("net", N_("净盈亏"), 96, **{":cellClass": NET_SIGN_CLASS_JS, ":comparator": _numeric_comparator_js("net_num")}, **RIGHT_KEEP_CELL_CLASS),
        _col("return_pct", N_("收益率"), 80, **RIGHT),
        _low(_col("duration", N_("持仓时长"), 96)),
        _col("entry_reason", N_("入场原因"), 320, tooltipField="entry_reason", cellClass=KERNEL_TEXT_CLASS),
        _col("exit_reason", N_("出场原因"), 120),
    ]
    prepared = [{**row, GROSS_SIGN_FIELD: shown_sign(row.get("gross")), NET_SIGN_FIELD: shown_sign(row.get("net"))} for row in rows]
    options = _options([_fit_header(c) for c in columns], prepared)
    options["suppressColumnVirtualisation"] = True  # 列不多，全部渲染（窄屏横向滚动也能看到入场原因等列）
    return options


def stats_group_grid_options(first_header: str, rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    # 分组键列固定在左，AG Grid 不让固定列伸缩；余下的宽度由八个数值列平分（各自不小于现宽）
    # v3：首列按最长的分组名放宽（中文 230 不变，英文的模型名较长），手机上收窄并可悬停看全名；数值列的表头可换行
    rows = list(rows)
    fit = max((text_px(str(row.get("key") or ""), per_char=7.4) for row in rows), default=0.0) + 24
    key_width = int(min(STATS_KEY_MAX, max(STATS_KEY_WIDTH, math.ceil(fit))))
    columns = [
        _col("key", first_header, key_width, pinned="left", tooltipField="key",
             **{":width": f"window.innerWidth < {PHONE_BELOW_PX} ? {STATS_KEY_PHONE_WIDTH} : {key_width}"}),
        _col("profit_loss_ratio", N_("盈亏比"), 100, **RIGHT, **_fill(100)),
        _col("profit_rate", N_("盈利率"), 105, **RIGHT, **_fill(105)),
        _col("win_rate", N_("胜率"), 100, **RIGHT, **_fill(100)),
        _col("count", N_("笔数"), 85, **RIGHT, **_fill(85)),
        _col("net_pnl", N_("净盈亏"), 110, **{":cellClass": NET_SIGN_CLASS_JS}, **RIGHT_KEEP_CELL_CLASS, **_fill(110)),
        _col("gross_pnl", N_("毛盈亏"), 110, **{":cellClass": GROSS_SIGN_CLASS_JS}, **RIGHT_KEEP_CELL_CLASS, **_fill(110)),
        _col("fees", N_("手续费"), 100, **RIGHT, **_fill(100)),
        _col("funding", N_("资金费"), 100, **RIGHT, **_fill(100)),
    ]
    columns = [columns[0], *({**_fit_header(c, wrap=True), "wrapHeaderText": True, "autoHeaderHeight": True} for c in columns[1:])]
    prepared = [{**row, GROSS_SIGN_FIELD: shown_sign(row.get("gross_pnl")), NET_SIGN_FIELD: shown_sign(row.get("net_pnl"))}
                for row in rows]
    return _options(columns, prepared)

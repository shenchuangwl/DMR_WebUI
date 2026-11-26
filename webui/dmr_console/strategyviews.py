"""策略与行情视图（v3，W2-G4）：策略页与 K 线页摘要栏的纯逻辑。不碰 NiceGUI、不碰网络；任何输入都不抛异常（W3-fix 补齐：不可哈希
的编号与状态按坏数据处理；金额格式化用 ``safefmt``，超出 80 位精度的坏数据显示「—」）。

策略页（只读）：
- 当前策略：生效模型的名称、一句话说明与介绍；开仓闸、运行方式、抑制原因、操作锁取状态条同名状态卡的文字与语气
  （与常驻状态条一致），模型状态版本取 ``/state.model.version``。
- 模型卡片（m1、m2、m3）：名称与一句话说明取自 ``labels``（``TRADE_MODEL_LABELS`` 与 ``MODEL_LABELS``）；状态徽标；
  按模型绩效；关键参数。
- 名单概况：成员数、有效性（取自 ``/state.list``）。

K 线页摘要栏：行情摘要、本合约持仓、近期成交、当前止损；以及给图表用的数据（未平仓持仓的止损段画到最新一根 K 线，P-18d）。

口径（页面「口径说明」与此一致）：
- 按模型绩效：``GET /stats?group_by=model`` 的分组按模型代码对号；笔数、净盈亏、胜率与统计页「按模型」表同一写法
  （``tradeviews.stats_group_rows``）。没有该模型的分组即 0 笔。手动（op）与无模型的成交不进任何模型卡；合计取 overall。
- 关键参数：``GET /config`` 里与该模型相关的项（按配置键对照，见 ``MODEL_CONFIG_KEYS``），按内核给的先后只读展示；
  修改在设置页。中文界面的名称照旧用内核原文；英文界面已知的键用本地译名，新键兜底用内核原文。
- 状态徽标：模型代码等于 ``/state.model.active`` 为「生效中」；本期预留的模型（m3）为「预留」；其余为「未生效」。
- 行情摘要：按本次取到的已收盘 K 线（Decimal）：最新收盘 = 末根收盘价；区间最高、最低 = 各根最高价、最低价的极值；
  区间涨跌幅 = (末根收盘 − 首根开盘) ÷ 首根开盘（首根开盘价不是正数时不计算）。
- 本合约持仓：``/positions`` 与 ``/positions/external`` 里该合约未平的持仓（同一编号只算一次）；距止损按
  ``riskviews.distance``，语气只是提示（≤ 5% 危险、≤ 15% 警示），不是风控规则。
- 近期成交：``/candles`` 的 ``trades``（内核只给已平仓、且在这段 K 线范围内的成交），按平仓时间从新到旧。
- 当前止损：``/candles`` 的 ``stops`` 里 ``to_ms`` 为空的段（持仓未平），图上画到最新一根 K 线为止。

国际化：控制台文字按当前语言（``tr``）；内核原文（中文界面的参数名称、名单原因、止损说明、新单位）原样透传。
模块级常量是源文（``N_``），页面直接用常量时自己 ``tr()``。本模块是纯逻辑，不导入 nicegui。
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import tzinfo
from decimal import Decimal, InvalidOperation
from typing import Any

from dmr_console import configview as C
from dmr_console import labels as L
from dmr_console import riskviews as R
from dmr_console import tradeviews as T
from dmr_console import views as V
from dmr_console.fmt import DASH, fmt_minute, fmt_number, fmt_remaining, fmt_time
from dmr_console.i18n import ZH_CN, N_, current_locale, tr, trn
from dmr_console.safefmt import fmt_money, fmt_signed_money
from dmr_console.state import StatusBar

MODEL_KEYS = ("m1", "m2", "m3")
RESERVED_MODELS = frozenset({"m3"})  # 本期只预留结构、入口与配置（labels：「模型 3 · AI（预留）」）
# 一句话说明：正好是 labels.MODEL_LABELS 里「· 」后面那半句（测试核对两种语言都一致）
MODEL_TAGLINES = {"m1": N_("完全自动化量化交易"), "m2": N_("接管手动订单"), "m3": N_("AI（预留）")}
# 介绍：依据内核各模型模块的说明（dmr_kernel/models/m1_strategy.py、m2_takeover.py、m3_reserved.py），只描述，不含规则判断
MODEL_DESCRIPTIONS = {
    "m1": N_("按选币名单自动开仓：短周期 DMR12 与长周期 DMR6 给出开仓信号，按名单分数从高到低开仓；"
             "出现反向信号时平仓或反手，持仓由系统挂止损保护。"),
    "m2": N_("自动接管清单内合约的手动持仓：模型 2 运行后新出现、名义金额在上下限之间的手动仓由系统接管并挂止损；"
             "其余登记为待确认，由操作员处理。"),
    "m3": N_("AI 模型的预留：本期只预留结构、入口与配置，启动请求一律拒绝，不产生任何交易。"),
}
STATUS_TEXTS = {"active": N_("生效中"), "inactive": N_("未生效"), "reserved": N_("预留")}
STATUS_TONES = {"active": "brand", "inactive": "neutral", "reserved": "unknown"}
STATUS_ICONS = {"active": "radio_button_checked", "inactive": "radio_button_unchecked", "reserved": "o_lock"}

# 每个模型的关键参数（GET /config 的键）。依据内核读取这些键的位置：模型 1 的开仓与预检（m1_strategy、coordinator、
# riskgate 的模型级日交易次数），模型 2 的识别与接管（m2_takeover），模型 3 的预留配置（m3_reserved.CONFIG_KEYS）。
MODEL_CONFIG_KEYS = {
    "m1": ("trade_notional_usdt", "leverage", "margin_mode", "timeframe_short", "timeframe_long", "require_direction_match",
           "daily_trade_limit"),
    "m2": ("takeover_symbols", "takeover_min_notional", "takeover_max_notional", "takeover_signal_exit", "pending_remind_min"),
    "m3": ("m3_form", "m3_ai_tier", "m3_exec_tier", "m3_master_switch", "m3_max_notional_usdt", "m3_max_symbols"),
}
# 已知键的本地名称（与内核 /config 的 label 同文）：中文界面仍显示内核原文，英文界面按这里的译文
PARAM_LABELS = {
    "trade_notional_usdt": N_("单笔名义金额"),
    "leverage": N_("杠杆"),
    "margin_mode": N_("保证金模式"),
    "timeframe_short": N_("短周期（入场）"),
    "timeframe_long": N_("长周期（定方向）"),
    "require_direction_match": N_("名单方向与信号方向一致才开"),
    "daily_trade_limit": N_("日交易次数上限（模型级，只停模型 1 新开仓）"),
    "takeover_symbols": N_("接管清单"),
    "takeover_min_notional": N_("自动接管的名义金额下限"),
    "takeover_max_notional": N_("自动接管的名义金额上限"),
    "takeover_signal_exit": N_("接管仓是否启用反向信号平仓"),
    "pending_remind_min": N_("待确认仓多久没处理就重复推送"),
    "m3_form": N_("模型 3 的形态"),
    "m3_ai_tier": N_("AI 档"),
    "m3_exec_tier": N_("执行档"),
    "m3_master_switch": N_("模型 3 总闸"),
    "m3_max_notional_usdt": N_("模型 3 资金上限"),
    "m3_max_symbols": N_("模型 3 持仓上限"),
}
CHOICE_LABELS = {"margin_mode": L.MARGIN_MODE_LABELS, "m3_ai_tier": L.M3_AI_TIER_LABELS, "m3_exec_tier": L.M3_EXEC_TIER_LABELS}
# 内核给的单位（代码类取值）→ 带单位的写法；不认识的单位原样透传（标为内核原文）
UNIT_FORMATS = {"倍": N_("{value} 倍"), "次": N_("{value} 次"), "个": N_("{value} 个"), "分钟": N_("{value} 分钟"),
                "秒": N_("{value} 秒")}
ASCII_UNITS = {"USDT": "{value} USDT", "%": "{value}%"}

_HUNDRED = Decimal(100)


# ------------------------------------------------------------------ 取值帮手

def _map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _dicts(value: Any) -> list[Mapping[str, Any]]:
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, (list, tuple)) else []


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _signed_tone(text: str, value: Any) -> str:
    """金额的涨跌语气：没有数是 neutral；舍入后是 0.00 用中性色 flat；其余按正负。"""
    number = R.dec(value)
    if number is None or text == DASH:
        return "neutral"
    if fmt_money(number) == "0.00":
        return "flat"
    return "up" if number > 0 else "down"


# ------------------------------------------------------------------ 模型状态与绩效

def model_status(key: str, active: Any) -> tuple[str, str, str]:
    """（状态代码, 文字, 语气）：生效中 / 未生效 / 预留。"""
    if key == active:
        code = "active"
    elif key in RESERVED_MODELS:
        code = "reserved"
    else:
        code = "inactive"
    return code, tr(STATUS_TEXTS[code]), STATUS_TONES[code]


@dataclass(frozen=True)
class Perf:
    loaded: bool = False  # 绩效数据到了没有（没到时全是破折号）
    count: str = DASH
    net: str = DASH
    net_tone: str = "neutral"  # up / down / flat / neutral
    win_rate: str = DASH
    has_trades: bool = False
    profit_loss_ratio: str = DASH  # 以下三项只在合计（指标块）里用
    wins: str = DASH
    losses: str = DASH


def _perf_of(block: Any) -> Perf:
    """一组统计 → 卡片上的数（写法与统计页「按模型」表相同：tradeviews.stats_group_rows；盈亏笔数是内核给的整数原样）。"""
    try:
        row = T.stats_group_rows([{"key": None, "stats": _map(block)}], "model")[0]
    except InvalidOperation:  # 统计表的格式化（tradeviews 用 fmt，与 v2 相同）遇到超出 80 位精度的坏数据：卡片显示「—」
        return Perf(loaded=True)
    count, wins, losses = (_int(_map(block).get(k)) for k in ("count", "wins", "losses"))
    return Perf(loaded=True, count=row["count"], net=row["net_pnl"], net_tone=_signed_tone(row["net_pnl"], _map(block).get("net_pnl")),
                win_rate=row["win_rate"], has_trades=bool(count), profit_loss_ratio=row["profit_loss_ratio"],
                wins=str(wins) if wins is not None else DASH, losses=str(losses) if losses is not None else DASH)


def model_perf(stats: Any, key: str) -> Perf:
    if stats is None:
        return Perf()
    for item in _dicts(_map(stats).get("groups")):
        if item.get("key") == key:
            return _perf_of(item.get("stats"))
    return Perf(loaded=True, count="0")  # 内核没有这个模型的分组：还没有它的成交


def overall_perf(stats: Any) -> Perf:
    """全部成交的合计（含手动与无模型的成交）。"""
    if not isinstance(stats, Mapping):
        return Perf()
    return _perf_of(stats.get("overall"))


def model_group_stats(stats: Any) -> dict | None:
    """控制器里的统计（与统计页同一套拉取：``{"overall", "mixed", "groups": {分组方式: [...]}}``）→ 本模块要的
    ``GET /stats?group_by=model`` 形状 ``{"overall", "groups": [...]}``；还没有统计时 None。也接受内核原样的形状。"""
    if not isinstance(stats, Mapping):
        return None
    groups = stats.get("groups")
    model = groups.get("model") if isinstance(groups, Mapping) else groups
    return {"overall": stats.get("overall"), "groups": model if isinstance(model, list) else []}


def stats_scope(query: Any, *, tz: tzinfo | None) -> str:
    """统计范围的文字。控制器的统计与统计页共用（同一浏览器会话）：统计页设了时间范围时这里照实写出起止，否则是全部成交。"""
    since, until = (_int(_map(query).get(k)) for k in ("since_ms", "until_ms"))
    if since is None and until is None:
        return tr("全部成交")
    return tr("统计页所选范围：{since} – {until}").format(since=fmt_minute(since, tz) if since is not None else DASH,
                                                       until=fmt_minute(until, tz) if until is not None else DASH)


# ------------------------------------------------------------------ 关键参数

@dataclass(frozen=True)
class Param:
    key: str
    label: str
    value: str
    kernel_label: bool = False  # 名称是内核原文（英文界面里要标 lang=zh-CN）
    kernel_value: bool = False  # 取值里带内核原文（不认识的单位）


def _param_label(key: str, raw: Mapping[str, Any]) -> tuple[str, bool]:
    kernel = raw.get("label") if isinstance(raw.get("label"), str) and raw.get("label") else None
    local = PARAM_LABELS.get(key)
    if kernel and (current_locale() == ZH_CN or local is None):
        return kernel, True
    if local is not None:
        return tr(local), False
    return key, False


def _param_value(key: str, raw: Mapping[str, Any]) -> tuple[str, bool]:
    value = raw.get("value")
    table = CHOICE_LABELS.get(key)
    if table is not None and isinstance(value, str):
        return L.label_of(table, value), False
    if value is None or isinstance(value, (bool, list)):
        return C.format_value(value), False
    text = str(value)
    unit = raw.get("unit") if isinstance(raw.get("unit"), str) else ""
    if not unit:
        return text, False
    if unit in UNIT_FORMATS:
        return tr(UNIT_FORMATS[unit]).format(value=text), False
    if unit in ASCII_UNITS:
        return ASCII_UNITS[unit].format(value=text), False
    return f"{text} {unit}", True


def model_params(config: Any, key: str) -> tuple[Param, ...]:
    """该模型的关键参数，按内核给的先后；内核没给的键不显示。"""
    wanted = MODEL_CONFIG_KEYS.get(key, ())
    out: list[Param] = []
    for raw in _dicts(config):
        item_key = raw.get("key")
        if not isinstance(item_key, str) or item_key not in wanted:
            continue
        label, kernel_label = _param_label(item_key, raw)
        value, kernel_value = _param_value(item_key, raw)
        out.append(Param(item_key, label, value, kernel_label, kernel_value))
    return tuple(out)


# ------------------------------------------------------------------ 模型卡片

@dataclass(frozen=True)
class ModelCard:
    key: str
    name: str  # 模型 1
    tagline: str  # 完全自动化量化交易
    title: str  # 模型 1 · 完全自动化量化交易（labels.MODEL_LABELS）
    description: str
    status: str  # active / inactive / reserved
    status_text: str
    status_tone: str
    status_icon: str
    perf: Perf
    params: tuple[Param, ...]


def active_model(state: Any) -> Any:
    return _map(_map(state).get("model")).get("active")


def model_cards(state: Any, stats: Any, config: Any) -> list[ModelCard]:
    """三张模型卡片（顺序固定 m1、m2、m3）。``stats`` 是 ``/stats?group_by=model`` 的结果（还没有就 None），
    ``config`` 是 ``/config`` 的条目（还没有就 None）。"""
    active = active_model(state)
    cards: list[ModelCard] = []
    for key in MODEL_KEYS:
        status, status_text, tone = model_status(key, active)
        cards.append(ModelCard(
            key=key, name=tr(L.TRADE_MODEL_LABELS[key]), tagline=tr(MODEL_TAGLINES[key]), title=tr(L.MODEL_LABELS[key]),
            description=tr(MODEL_DESCRIPTIONS[key]), status=status, status_text=status_text, status_tone=tone,
            status_icon=STATUS_ICONS[status], perf=model_perf(stats, key), params=model_params(config, key)))
    return cards


# ------------------------------------------------------------------ 当前策略

@dataclass(frozen=True)
class Current:
    key: Any  # 生效模型代码（没有状态时 None）
    name: str
    tagline: str
    title: str
    description: str
    gate: str
    gate_tone: str
    gate_sub: str
    run_mode: str
    run_mode_tone: str
    suppressions: str  # 「无」或「N 项」
    suppressions_tone: str
    suppression_count: int | None
    suppression_names: str  # 状态条同名状态卡的文字（名称列表）
    op_locks: str
    op_locks_tone: str
    version: str


def current_strategy(state: Any, bar: StatusBar) -> Current:
    """当前策略主卡。开仓闸、运行方式、抑制原因、操作锁的文字与语气取状态条同名状态卡（``bar``，与常驻状态条一致）。"""
    model = _map(_map(state).get("model"))
    key = model.get("active")
    if isinstance(key, str) and key in L.MODEL_LABELS:
        name, title = tr(L.TRADE_MODEL_LABELS[key]), tr(L.MODEL_LABELS[key])
        tagline, description = tr(MODEL_TAGLINES[key]), tr(MODEL_DESCRIPTIONS[key])
    elif key is not None:
        name = title = str(key)  # 新的模型代码：原样显示，不吞掉
        tagline = description = ""
    else:
        name = title = DASH
        tagline = description = ""
    gate_chip, run_chip = bar.chip("gate"), bar.chip("run_mode")
    sup_chip, lock_chip = bar.chip("suppressions"), bar.chip("op_locks")
    gate = model.get("gate")
    managed = _int(_map(_map(state).get("counts")).get("managed"))
    suppressions = model.get("suppressions")
    count = len(suppressions) if isinstance(suppressions, list) else None
    if count is None:
        sup_text = sup_chip.text
    elif count == 0:
        sup_text = tr("无")
    else:
        sup_text = trn("{n} 项", count).format(n=count)
    version = _int(model.get("version"))
    return Current(
        key=key, name=name, tagline=tagline, title=title, description=description,
        gate=L.label_of(L.GATE_LABELS, gate) if gate is not None else gate_chip.text, gate_tone=gate_chip.tone,
        gate_sub=tr("托管中 {n} 个").format(n=managed) if managed is not None else "",
        run_mode=run_chip.text, run_mode_tone=run_chip.tone,
        suppressions=sup_text, suppressions_tone=sup_chip.tone, suppression_count=count,
        suppression_names=sup_chip.text if count else "",
        op_locks=lock_chip.text, op_locks_tone=lock_chip.tone,
        version=str(version) if version is not None else DASH)


# ------------------------------------------------------------------ 名单概况

@dataclass(frozen=True)
class ListOverview:
    status: str
    tone: str
    members: str
    valid_until: str
    left: str
    reason: str  # 内核原文（无效或未接入的原因）


def list_overview(state: Any, *, now_ms: int, tz: tzinfo | None) -> ListOverview:
    info = _map(state).get("list")
    if not isinstance(info, Mapping):
        return ListOverview(tr("未知"), "unknown", DASH, DASH, DASH, "")
    reason = info.get("reason") if isinstance(info.get("reason"), str) else ""
    count = _int(info.get("member_count"))
    until = _int(info.get("valid_until_ms"))
    members = str(count) if count is not None else DASH
    valid_until = fmt_time(until, tz) if until is not None else DASH
    left = fmt_remaining(until - now_ms) if until is not None else DASH
    if info.get("known") is False:
        return ListOverview(tr("未接入"), "unknown", members, valid_until, left, reason)
    if info.get("valid") is True:
        return ListOverview(tr("有效"), "ok", members, valid_until, left, "")
    if info.get("valid") is False:
        return ListOverview(tr("无效"), "warn", members, valid_until, left, reason)
    return ListOverview(tr("未知"), "unknown", members, valid_until, left, reason)


# ------------------------------------------------------------------ K 线：行情摘要

def _bars(data: Any) -> list[tuple[int, Decimal, Decimal, Decimal, Decimal]]:
    """已收盘 K 线（开盘时间, 开, 高, 低, 收），按时间升序；坏条目跳过。数值用 Decimal（内核给浮点数也按十进制文字解析）。"""
    out: list[tuple[int, Decimal, Decimal, Decimal, Decimal]] = []
    for item in _map(data).get("candles") if isinstance(_map(data).get("candles"), list) else []:
        if not isinstance(item, (list, tuple)) or len(item) < 5:
            continue
        ts = _int(item[0])
        values = [R.dec(v) for v in item[1:5]]
        if ts is None or any(v is None for v in values):
            continue
        out.append((ts, *values))  # type: ignore[arg-type]
    out.sort(key=lambda bar: bar[0])
    return out


@dataclass(frozen=True)
class MarketSummary:
    count: int = 0
    last_close: str = DASH
    high: str = DASH
    low: str = DASH
    change: str = DASH
    change_tone: str = "neutral"
    first_open: str = DASH  # 首根开盘价（区间涨跌幅的基准）
    first_time: str = DASH
    last_time: str = DASH

    @property
    def loaded(self) -> bool:
        return self.count > 0


def _change_text(change: Decimal) -> tuple[str, str]:
    text = fmt_money(change * _HUNDRED, 2)
    if text == DASH:  # 坏数据：大到无法格式化
        return DASH, "neutral"
    if text == "0.00":
        return "0.00%", "flat"
    return ("+" + text if change > 0 else text) + "%", "up" if change > 0 else "down"


def market_summary(data: Any, *, tz: tzinfo | None) -> MarketSummary:
    bars = _bars(data)
    if not bars:
        return MarketSummary()
    first, last = bars[0], bars[-1]
    high, low = max(bar[2] for bar in bars), min(bar[3] for bar in bars)
    change, tone = DASH, "neutral"
    if first[1] > 0:
        change, tone = _change_text((last[4] - first[1]) / first[1])
    return MarketSummary(count=len(bars), last_close=fmt_number(last[4]), high=fmt_number(high), low=fmt_number(low),
                         change=change, change_tone=tone, first_open=fmt_number(first[1]), first_time=fmt_minute(first[0], tz),
                         last_time=fmt_minute(last[0], tz))


# ------------------------------------------------------------------ K 线：本合约持仓

def symbol_positions(registered: Any, external: Any, symbol: str) -> list[dict]:
    """该合约未平的持仓（登记持仓在前，待确认与外部在后，各按编号）。同一编号只算一次。"""
    wanted = symbol.strip().upper() if isinstance(symbol, str) else ""
    if not wanted:
        return []
    rows: list[dict] = []
    seen: set[Any] = set()
    for items in (registered, external):
        bucket: list[dict] = []
        for item in _dicts(items):
            name = item.get("symbol")
            if item.get("status") == "closed" or not isinstance(name, str) or name.strip().upper() != wanted:
                continue
            key = item.get("id")
            if key is not None and not isinstance(key, bool):
                try:
                    if key in seen:
                        continue
                    seen.add(key)
                except TypeError:  # 不可哈希的编号（坏数据）：不去重
                    pass
            side, status, protection = item.get("side"), item.get("status"), item.get("protection_state")
            distance = R.distance(side, item.get("mark_price"), item.get("stop_price"))
            pnl = fmt_signed_money(item.get("unrealized_pnl"))
            note = item.get("stop_note")
            bucket.append({
                "id": key,
                "side": V.label(L.SIDE_LABELS, side), "side_code": side if isinstance(side, str) else "",
                "status": V.label(L.POSITION_STATUS_LABELS, status), "status_code": status if isinstance(status, str) else "",
                "ownership": V.label(L.OWNERSHIP_LABELS, item.get("ownership")),
                "qty": fmt_number(item.get("qty")), "avg_price": fmt_number(item.get("avg_price")),
                "mark_price": fmt_number(item.get("mark_price")),
                "pnl": pnl, "pnl_tone": _signed_tone(pnl, item.get("unrealized_pnl")),
                "stop": V.stop_text(item), "stop_note": isinstance(note, str) and bool(note),
                "stop_distance": R.fmt_ratio(distance), "stop_tone": R.distance_tone(distance),
                "protection": V.label(L.PROTECTION_LABELS, protection),
                "protection_code": protection if isinstance(protection, str) else "",
                "leverage": V.leverage_text(item),
                "danger": R.registered(status) and protection == "none",
            })
        bucket.sort(key=lambda row: (_int(row["id"]) is None, _int(row["id"]) or 0, str(row["id"])))
        rows.extend(bucket)
    return rows


# ------------------------------------------------------------------ K 线：近期成交与当前止损

def _when(trade: Mapping[str, Any]) -> int:
    return _int(trade.get("close_ms")) or _int(trade.get("open_ms")) or 0


def recent_trades(data: Any, *, tz: tzinfo | None, limit: int = 5) -> tuple[list[dict], int]:
    """（最近的几笔, 这段 K 线里的总笔数）。来自 ``/candles`` 的 trades，按平仓时间（没有就开仓时间）从新到旧。"""
    trades = _dicts(_map(data).get("trades"))
    rows: list[dict] = []
    for trade in sorted(trades, key=_when, reverse=True)[:max(limit, 0)]:
        side, reason = trade.get("side"), trade.get("exit_reason")
        rows.append({
            "id": trade.get("position_id"),
            "side": V.label(L.SIDE_LABELS, side), "side_code": side if isinstance(side, str) else "",
            "open_price": fmt_number(trade.get("open_price")), "close_price": fmt_number(trade.get("close_price")),
            "opened": fmt_minute(trade.get("open_ms"), tz), "closed": fmt_minute(trade.get("close_ms"), tz),
            "exit_reason": V.label(L.EXIT_REASON_LABELS, reason) if reason is not None else DASH,
        })
    return rows, len(trades)


def _is_open_stop(stop: Mapping[str, Any]) -> bool:
    return stop.get("to_ms") is None and _int(stop.get("from_ms")) is not None and R.dec(stop.get("price")) is not None


def current_stops(data: Any, *, tz: tzinfo | None) -> list[dict]:
    """未平仓持仓的当前止损（``stops`` 里 ``to_ms`` 为空的段）：持仓编号、止损价、自何时起。"""
    return [{"id": stop.get("position_id"), "price": fmt_number(stop.get("price")), "since": fmt_minute(stop.get("from_ms"), tz)}
            for stop in _dicts(_map(data).get("stops")) if _is_open_stop(stop)]


def chart_data(data: Any) -> Any:
    """K 线图用的数据（P-18d）：未平仓持仓的止损段（``to_ms`` 为空）补上终点 = 最新一根 K 线的开盘时间（设定时刻更晚时取设定
    时刻），于是 ``tradeviews.kline_option`` 会把它画到最新一根。其余原样；不改入参；没有要补的就返回原对象。"""
    if not isinstance(data, Mapping):
        return data
    stops = data.get("stops")
    bars = _bars(data)
    if not bars or not isinstance(stops, list) or not any(isinstance(s, Mapping) and _is_open_stop(s) for s in stops):
        return data
    last = bars[-1][0]
    patched = [dict(stop, to_ms=max(last, stop["from_ms"])) if isinstance(stop, Mapping) and _is_open_stop(stop) else stop
               for stop in stops]
    return {**data, "stops": patched}


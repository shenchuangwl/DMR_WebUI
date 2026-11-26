"""风险视图（v3）：总览、风险中心与持仓页共用的纯逻辑。内容包括敞口、资金利用率、距强平价与止损价的距离、风控余量条。

口径（页面上的「口径说明」与 docs/产品说明.md 同步）：
- 名义金额 = |数量| × 标记价；没有有效标记价时改用开仓均价。
  多头、空头分别加总；净敞口 = 多头 − 空头，总敞口 = 多头 + 空头。已平仓的不计；同一持仓编号只计一次。
- 已用保证金 = 权益 − 可用保证金；资金利用率 = 已用保证金 ÷ 权益。权益缺失或 ≤ 0 时不计算。
- 距强平价：多头为 (标记价 − 强平价) ÷ 标记价，空头为 (强平价 − 标记价) ÷ 标记价；距止损价算法相同。
  正数表示离触发还有多远，≤ 0 表示已到或已越过。强平价、止损价缺失或 ≤ 0 时不计算。
- 余量条的文字、语气与阈值直接取状态条的同名状态卡（``state.headroom_chips``），这里只补「已用比例」。
- 距离的提示语气（≤ 5% 为危险，≤ 15% 为警示）只是显示提示，不是风控规则，不影响任何操作或校验（校验都在内核）。

只对内核给出的数做加减乘除（Decimal，不经 float），任何输入都不抛异常（W3-fix 补齐：不可哈希的编号与状态按坏数据处理；金额格式化
用 ``safefmt``，数大到超出 80 位精度时显示「—」）。本模块是纯逻辑，不导入 nicegui。
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from dmr_console import labels as L
from dmr_console import views as V
from dmr_console.fmt import DASH, fmt_number, sign_of
from dmr_console.safefmt import fmt_money, fmt_signed_money
from dmr_console.state import headroom_chips

DANGER_DISTANCE = Decimal("0.05")
WARN_DISTANCE = Decimal("0.15")
SIDES = ("LONG", "SHORT")
_ZERO = Decimal(0)
_ONE = Decimal(1)
_HUNDRED = Decimal(100)


def dec(value: Any) -> Decimal | None:
    """内核的数值（字符串或数字）转 Decimal。空值、布尔、无法解析、非有限值一律返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _items(lists: Iterable[Any]) -> list[Mapping[str, Any]]:
    """合并多张持仓表：跳过非对象、已平仓；同一编号只留第一次出现的。"""
    out: list[Mapping[str, Any]] = []
    seen: set[Any] = set()
    for items in lists:
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, Mapping) or item.get("status") == "closed":
                continue
            key = item.get("id")
            if key is not None and not isinstance(key, bool):
                try:
                    if key in seen:
                        continue
                    seen.add(key)
                except TypeError:  # 不可哈希的编号（列表、对象等坏数据）：不去重，照常计入
                    pass
            out.append(item)
    return out


def registered(status: Any) -> bool:
    """登记持仓的状态（接管中、托管中、平仓中）？只认字符串；不可哈希的坏数据按「不是」处理，不抛异常。"""
    return isinstance(status, str) and status in L.REGISTERED_STATUSES


# ------------------------------------------------------------------ 账户

def account(state: Any) -> tuple[Decimal | None, Decimal | None]:
    """（权益, 可用保证金）。内核声明账户未知（known=False）时两者都是 None。"""
    acc = state.get("account") if isinstance(state, Mapping) else None
    if not isinstance(acc, Mapping) or acc.get("known") is False:
        return None, None
    return dec(acc.get("equity")), dec(acc.get("available"))


def margin_used(state: Any) -> Decimal | None:
    equity, available = account(state)
    if equity is None or available is None:
        return None
    return equity - available


def margin_usage(state: Any) -> Decimal | None:
    """资金利用率（0–1 的比值；可能 < 0 或 > 1，原样反映内核的数）。"""
    equity, available = account(state)
    if equity is None or available is None or equity <= 0:
        return None
    return (equity - available) / equity


# ------------------------------------------------------------------ 敞口

def notional(item: Mapping[str, Any]) -> Decimal | None:
    qty = dec(item.get("qty"))
    price = dec(item.get("mark_price"))
    if price is None or price <= 0:
        price = dec(item.get("avg_price"))
    if qty is None or price is None or price <= 0:
        return None
    return abs(qty) * price


@dataclass
class SymbolExposure:
    symbol: str
    long: Decimal = _ZERO
    short: Decimal = _ZERO

    @property
    def gross(self) -> Decimal:
        return self.long + self.short

    @property
    def net(self) -> Decimal:
        return self.long - self.short


@dataclass
class Exposure:
    long: Decimal = _ZERO
    short: Decimal = _ZERO
    counted: int = 0
    skipped: int = 0  # 方向不明或算不出名义金额的持仓数（页面要说明「有 N 个未计入」）
    by_symbol: list[SymbolExposure] = field(default_factory=list)

    @property
    def gross(self) -> Decimal:
        return self.long + self.short

    @property
    def net(self) -> Decimal:
        return self.long - self.short


def exposure(*position_lists: Any) -> Exposure:
    """多张持仓表（例如登记持仓、待确认与外部持仓）的名义敞口，按合约汇总，按总敞口从大到小排列。"""
    result = Exposure()
    table: dict[str, SymbolExposure] = {}
    for item in _items(position_lists):
        side, value = item.get("side"), notional(item)
        symbol = item.get("symbol") if isinstance(item.get("symbol"), str) and item.get("symbol") else DASH
        if side not in SIDES or value is None:
            result.skipped += 1
            continue
        row = table.setdefault(symbol, SymbolExposure(symbol))
        if side == "LONG":
            row.long += value
            result.long += value
        else:
            row.short += value
            result.short += value
        result.counted += 1
    result.by_symbol = sorted(table.values(), key=lambda r: (-r.gross, r.symbol))
    return result


def unrealized_total(*position_lists: Any) -> tuple[Decimal | None, int]:
    """未实现盈亏合计与计入的持仓数；一个有效值都没有时返回 (None, 0)。"""
    total, count = _ZERO, 0
    for item in _items(position_lists):
        value = dec(item.get("unrealized_pnl"))
        if value is not None:
            total += value
            count += 1
    return (total, count) if count else (None, 0)


# ------------------------------------------------------------------ 距离

def distance(side: Any, mark: Any, target: Any) -> Decimal | None:
    m, t = dec(mark), dec(target)
    if m is None or t is None or m <= 0 or t <= 0:
        return None
    if side == "LONG":
        return (m - t) / m
    if side == "SHORT":
        return (t - m) / m
    return None


def distance_tone(value: Decimal | None) -> str:
    if value is None:
        return "unknown"
    if value <= DANGER_DISTANCE:
        return "danger"
    if value <= WARN_DISTANCE:
        return "warn"
    return "ok"


def fmt_ratio(value: Decimal | None, places: int = 2) -> str:
    """比值显示成百分数（四舍五入到 places 位，带千分位，不显示 -0.00）。大到无法格式化（坏数据）时也是「—」。"""
    text = DASH if value is None else fmt_money(value * _HUNDRED, places)
    return DASH if text == DASH else text + "%"


def position_risk_rows(*position_lists: Any) -> list[dict]:
    """持仓风险表：按距强平价从近到远排列，算不出距离的排在最后。单元格写法与持仓表相同。"""
    rows: list[dict] = []
    for item in _items(position_lists):
        side = item.get("side")
        liq = distance(side, item.get("mark_price"), item.get("liquidation_price"))
        stop = distance(side, item.get("mark_price"), item.get("stop_price"))
        value = notional(item)
        protection = item.get("protection_state")
        is_registered = registered(item.get("status"))
        rows.append({
            "id": item.get("id"),
            "symbol": item.get("symbol") if isinstance(item.get("symbol"), str) and item.get("symbol") else DASH,
            "side": V.label(L.SIDE_LABELS, side),
            "side_code": side if isinstance(side, str) else "",
            "ownership": V.label(L.OWNERSHIP_LABELS, item.get("ownership")),
            "protection": V.label(L.PROTECTION_LABELS, protection),
            "protection_code": protection if isinstance(protection, str) else "",
            "leverage": V.leverage_text(item),
            "notional": DASH if value is None else fmt_money(value),
            "mark": fmt_number(item.get("mark_price")),
            "liquidation": fmt_number(item.get("liquidation_price")),
            "liq_distance": fmt_ratio(liq),
            "liq_tone": distance_tone(liq),
            "stop": V.stop_text(item),
            "stop_distance": fmt_ratio(stop),
            "stop_tone": distance_tone(stop),
            "pnl": fmt_signed_money(item.get("unrealized_pnl")),
            "pnl_sign": sign_of(item.get("unrealized_pnl")),
            "danger": is_registered and protection == "none",
            "_liq": liq,
        })
    rows.sort(key=lambda r: (r["_liq"] is None, r["_liq"] if r["_liq"] is not None else _ZERO, str(r["symbol"])))
    for row in rows:
        del row["_liq"]
    return rows


# ------------------------------------------------------------------ 风控余量条

def _used_ratio(key: str, state: Mapping[str, Any]) -> Decimal | None:
    risk = state.get("risk") if isinstance(state.get("risk"), Mapping) else {}
    limits = state.get("limits") if isinstance(state.get("limits"), Mapping) else {}
    if key == "margin_symbols":
        used, reserved, cap = dec(limits.get("used")), dec(limits.get("reserved")), dec(limits.get("cap"))
        if used is None or cap is None or cap <= 0:
            return None
        return (used + (reserved or _ZERO)) / cap
    if key == "margin_daily_loss":
        remaining, limit = dec(risk.get("daily_loss_remaining")), dec(risk.get("daily_loss_limit"))
    elif key == "margin_drawdown":
        remaining, limit = dec(risk.get("drawdown_remaining_pct")), dec(risk.get("max_drawdown_pct"))
    else:
        return None
    if remaining is None or limit is None or limit <= 0:
        return None
    return (limit - remaining) / limit


def headroom_meters(state: Any) -> list[dict]:
    """风控余量条。顺序与状态条相同：合约数、日亏损、回撤、开仓次数、模型日亏损余量、风控状态。

    每项包含 key、label、text、tone、detail（与状态卡相同）、ratio（已用比例，没有上限时为 None）、
    fill（0–1，供进度条使用）和 ratio_text。"""
    data = state if isinstance(state, Mapping) else {}
    rows: list[dict] = []
    try:
        chips = headroom_chips(data)
    except InvalidOperation:  # 状态卡的金额格式化（state 用 fmt，与 v2 相同）遇到超出 80 位精度的坏数据：不画余量条
        return rows
    for chip in chips:
        ratio = _used_ratio(chip.key, data)
        fill = None if ratio is None else min(max(ratio, _ZERO), _ONE)
        rows.append({"key": chip.key, "label": chip.label, "text": chip.text, "tone": chip.tone, "detail": chip.detail,
                     "ratio": ratio, "fill": fill, "ratio_text": fmt_ratio(ratio)})
    return rows


# ------------------------------------------------------------------ v3 W2-G1 追加：总览与风险中心页的整理函数
# （只在文件末尾追加，上面的函数与口径不动。界面文字的英文在 i18n/en_US/risk.py。）

from dmr_console.i18n import tr, trn  # noqa: E402 - 追加段的导入（W2-G1 只在文件末尾改动）

COUNT_KEYS = ("managed", "unprotected", "taking_over", "closing", "pending", "external")
PROTECTION_TONES = {"system": "ok", "external": "info", "rebuilding": "warn"}
RISK_ALERT_LEVELS = ("warning", "critical")
LEADERS = 5  # 总览「持仓快照」取几个


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def position_counts(state: Any) -> dict[str, int | None]:
    """/state 的持仓计数：托管中、无保护、接管中、平仓中、待确认、外部。整数原样，缺失或坏值为 None。"""
    counts = state.get("counts") if isinstance(state, Mapping) else None
    counts = counts if isinstance(counts, Mapping) else {}
    return {key: _count(counts.get(key)) for key in COUNT_KEYS}


def counts_tone(counts: Mapping[str, int | None]) -> str:
    """持仓计数的语气，与状态条同一规则：有无保护持仓为危险，有待确认为警示，其余中性；托管数都没有时为未知。"""
    if counts.get("managed") is None and counts.get("unprotected") is None and counts.get("pending") is None:
        return "unknown"
    if (counts.get("unprotected") or 0) > 0:
        return "danger"
    if (counts.get("pending") or 0) > 0:
        return "warn"
    return "neutral"


def daily_loss_headroom(state: Any) -> tuple[Decimal | None, Decimal | None]:
    """（日亏损余量, 日亏损限额）：内核 ``risk.daily_loss_remaining`` 与 ``risk.daily_loss_limit``，坏值为 None。"""
    risk = state.get("risk") if isinstance(state, Mapping) else None
    if not isinstance(risk, Mapping):
        return None, None
    return dec(risk.get("daily_loss_remaining")), dec(risk.get("daily_loss_limit"))


def protection_tone(item: Mapping[str, Any]) -> str:
    """保护状态的语气：系统保护 ok、外部保护 info、重建中 warn；登记持仓（接管中、托管中、平仓中）无保护为危险，
    待确认与外部仓本来就不受系统保护，无保护时中性（与持仓表只给登记仓标红的规则相同）。"""
    code = item.get("protection_state")
    if code == "none":
        return "danger" if registered(item.get("status")) else "neutral"
    return PROTECTION_TONES.get(code, "neutral") if isinstance(code, str) else "neutral"


def pnl_leaders(*position_lists: Any, limit: int = LEADERS) -> tuple[list[dict], int]:
    """持仓快照：按 |未实现盈亏| 从大到小取前 ``limit`` 个（没有有效盈亏的排在最后；相同时按合约、编号）。
    返回（行, 计入的持仓总数）。持仓表的合并规则同 ``exposure``：跳过已平，同一编号只计一次。"""
    items = _items(position_lists)

    def order(item: Mapping[str, Any]) -> tuple:
        value = dec(item.get("unrealized_pnl"))
        symbol = item.get("symbol") if isinstance(item.get("symbol"), str) else ""
        return (value is None, -abs(value) if value is not None else _ZERO, symbol, str(item.get("id")))

    rows = []
    for item in sorted(items, key=order)[:max(int(limit), 0)]:
        side, status = item.get("side"), item.get("status")
        rows.append({
            "id": item.get("id"),
            "symbol": item.get("symbol") if isinstance(item.get("symbol"), str) and item.get("symbol") else DASH,
            "side": V.label(L.SIDE_LABELS, side),
            "side_code": side if isinstance(side, str) else "",
            "status": V.label(L.POSITION_STATUS_LABELS, status),
            "status_code": status if isinstance(status, str) else "",
            "pnl": fmt_signed_money(item.get("unrealized_pnl")),
            "pnl_sign": sign_of(item.get("unrealized_pnl")),
            "protection": V.label(L.PROTECTION_LABELS, item.get("protection_state")),
            "protection_tone": protection_tone(item),
        })
    return rows, len(items)


def risk_alerts(alerts: Any) -> list[Mapping[str, Any]]:
    """风险中心只列警告与严重级别的告警，保持内核给的顺序（新的在前）。"""
    if not isinstance(alerts, list):
        return []
    return [a for a in alerts if isinstance(a, Mapping) and a.get("level") in RISK_ALERT_LEVELS]


def exposure_rows(result: Exposure) -> list[dict]:
    """敞口按合约的表格行（与 ``result.by_symbol`` 同序：总敞口从大到小）。净敞口带正负号。"""
    return [{"symbol": row.symbol, "long": fmt_money(row.long), "short": fmt_money(row.short), "net": fmt_signed_money(row.net),
             "net_sign": sign_of(row.net), "gross": fmt_money(row.gross)} for row in result.by_symbol]


NOTE_KEYS = ("notional", "margin", "unrealized", "distance", "headroom", "tone", "leaders")


def method_notes(*keys: str) -> list[tuple[str, str]]:
    """「口径说明」条目（当前语言），与本模块说明一致。不给 ``keys`` 时按 ``NOTE_KEYS`` 的顺序给出全部；不认识的键跳过。"""
    texts = {
        "notional": tr("名义金额 = |数量| × 标记价；没有有效标记价时改用开仓均价。多头、空头分别加总；净敞口 = 多头 − 空头，"
                       "总敞口 = 多头 + 空头。已平仓的不计；同一持仓编号只计一次；登记持仓与待确认、外部持仓都计入。"),
        "margin": tr("已用保证金 = 权益 − 可用保证金；资金利用率 = 已用保证金 ÷ 权益。权益缺失或 ≤ 0 时不计算。"),
        "unrealized": tr("未实现盈亏合计 = 登记持仓与待确认、外部持仓的未实现盈亏之和（内核给出的数，同一持仓编号只计一次）。"),
        "distance": tr("距强平价：多头为 (标记价 − 强平价) ÷ 标记价，空头为 (强平价 − 标记价) ÷ 标记价；距止损价算法相同。"
                       "正数表示离触发还有多远，≤ 0 表示已到或已越过。强平价、止损价缺失或 ≤ 0 时不计算。"),
        "headroom": tr("余量条的文字、语气与阈值直接取状态条的同名状态卡，这里只补「已用比例」：(上限 − 余量) ÷ 上限，合约数为 "
                       "(已占 + 预占) ÷ 上限；当日盈利时余量会大于上限，已用比例为负。内核没有给出上限的项不计算比例。"),
        "tone": tr("距离的提示语气（≤ {danger} 为危险，≤ {warn} 为警示）仅提示：只用来着色，不是风控规则，"
                   "不影响任何操作或校验（校验都在内核）。").format(danger=fmt_ratio(DANGER_DISTANCE, 0),
                                                         warn=fmt_ratio(WARN_DISTANCE, 0)),
        "leaders": trn("持仓快照按未实现盈亏的绝对值从大到小取前 {n} 个（登记持仓与待确认、外部持仓）。", LEADERS).format(n=LEADERS),
    }
    wanted = keys or NOTE_KEYS
    return [(key, texts[key]) for key in wanted if key in texts]


"""引擎模式（``DMR_ENV=engine``，bit 多币种引擎）的页面数据整理（P4 WM-09，接口约定 §6）。纯逻辑：不碰 NiceGUI、不碰网络；
任何输入都不抛异常（坏数据按「没有」处理，显示占位）。

规则：

- **唯一的模式判断**是 ``is_engine(state, env_hint)``。控制台别处凡是引擎模式才有的行为，入口都经过它（RC1，
  ``tests/console/test_console_engine_default_unchanged.py`` 机器检查）；``/state.engine`` 也只在本模块里读。
- 缺省模式的纯逻辑文件（``views``、``riskviews``、``operations``、``tradeviews``、``components/grids``、``components/theme``）
  一个字不改：本模块调用它们现成的纯函数，拿到结果再加工。
- 引擎状态的唯一来源是 ``/state.engine``（P3 约定 §6.3）。各列表接口响应里的引擎注记不单独解析。
- 内核给的文字（原因、说明、设置项的名字）原样显示，不翻译；引擎写进账本的代码值按本模块的对照表换成中文，
  不认识的值原样显示。数字为空显示「—」（``fmt.DASH``），不显示 0。

国际化：控制台自己的文字按当前语言（``tr``）；模块级常量是源文（``N_``），页面直接用常量时要自己 ``tr()``。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import tzinfo
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Mapping

from dmr_console import analytics as A
from dmr_console import configview as C
from dmr_console import labels as L
from dmr_console import operations as O
from dmr_console import state as S
from dmr_console import strategyviews as SV
from dmr_console import tradeviews as T
from dmr_console import views as V
from dmr_console.components import grids as G
from dmr_console.fmt import DASH, fmt_age, fmt_clock, fmt_money, fmt_number, fmt_span, fmt_time
from dmr_console.i18n import N_, tr, trn
from dmr_console.link import LinkStatus

ENGINE_ENV = "engine"

# ------------------------------------------------------------------ 取值帮手（坏数据一律当作没有）


def _map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _dec(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _dicts(value: Any) -> list[dict]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, (list, tuple)) else []


def _fixed(value: Any, places: int) -> str:
    """数值按固定小数位显示（四舍五入）；解析不了显示「—」。"""
    number = _dec(value)
    if number is None:
        return DASH
    quantum = Decimal(1).scaleb(-places)
    rounded = number.quantize(quantum, rounding=ROUND_HALF_UP)
    if rounded == 0:
        rounded = abs(rounded)
    return format(rounded, "f")


def _seconds(ms: Any) -> str:
    """毫秒 → 「{n} 秒」（一位小数）；不是数显示「—」。"""
    number = _dec(ms)
    if number is None:
        return DASH
    return tr("{n} 秒").format(n=_fixed(number / 1000, 1))


def _clip(text: str, limit: int = 80) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


# ------------------------------------------------------------------ 模式判断（唯一）

def is_engine(state: Any, env_hint: str | None = None) -> bool:
    """/state 说 env == "engine"；还没有状态时看登录页探测到的 env_hint。"""
    if isinstance(state, Mapping):
        env = state.get("env")
        if isinstance(env, str) and env:
            return env == ENGINE_ENV
    return env_hint == ENGINE_ENV


def engine_of(state: Any) -> Mapping[str, Any]:
    """``/state.engine``（引擎状态的唯一来源）；没有就是空字典。"""
    return _map(_map(state).get("engine"))


def link_of(state: Any) -> str | None:
    """``/state.engine.link``：``ok``、``lost``、``missing``；没有给出时是 None。"""
    link = engine_of(state).get("link")
    return link if link in ("ok", "lost", "missing") else None


def effective_of(state: Any) -> Mapping[str, Any]:
    """引擎实际拿到的设置（``/state.engine.bridge.effective``）；还没写成过是空字典。"""
    return _map(_map(engine_of(state).get("bridge")).get("effective"))


def _heartbeat_age_ms(engine: Mapping[str, Any], now_ms: int) -> int | None:
    beat = _int(engine.get("heartbeat_ms"))
    if beat is not None:
        return max(now_ms - beat, 0)
    age = _int(engine.get("heartbeat_age_ms"))
    return max(age, 0) if age is not None else None


# ------------------------------------------------------------------ 超时、切换目标、轮询

ENGINE_OPS_TIMEOUT_S = 8.0  # 引擎模式下 /ops/ 的请求总时限（P4-D18）：三个确认接口最多同步等 2 秒，加上准入、读账本、落盘
ENGINE_SWITCH_TARGETS = ("m1", "m2")  # 引擎模式的切换弹窗只列模型一、模型二（operations.SWITCH_TARGETS 不动）
ENGINE_RUNNING_STATUSES = frozenset({"accepted", "running"})
ENGINE_POLL_LIMIT_S = 90.0  # 确认弹窗收到「进行中」后最多轮询这么久

# ------------------------------------------------------------------ 横幅（§6.2）

ENGINE_DRY_BANNER = N_("演练：不发真实订单")
ENGINE_LIVE_BANNER = N_("真实交易")
ENGINE_UNKNOWN_BANNER = N_("引擎模式未知：还没有连上引擎")
ENGINE_LOST_BANNER = N_("引擎失联")
ENGINE_MISSING_BANNER = N_("读不到引擎账本：持仓、订单、逐笔暂时显示不出来")
ENGINE_ENV_BANNER_KEYS = ("engine_dry", "engine_live", "engine_unknown")  # 放进顶栏环境徽标的位置


def engine_banners(state: Any, now_ms: int, *, tz: tzinfo | None = None) -> tuple[S.Banner, ...]:
    """引擎模式的横幅：先是环境类（演练 / 真实 / 未知，取自引擎心跳写下的模式，不看 env），再是链路类（失联 / 读不到账本）。"""
    engine = engine_of(state)
    mode = engine.get("mode")
    banners: list[S.Banner] = []
    if mode == "dry":
        banners.append(S.Banner("engine_dry", tr(ENGINE_DRY_BANNER), "warn"))
    elif mode == "live":
        banners.append(S.Banner("engine_live", tr(ENGINE_LIVE_BANNER), "danger"))
    else:
        banners.append(S.Banner("engine_unknown", tr(ENGINE_UNKNOWN_BANNER), "warn"))
    link = link_of(state)
    if link == "lost":
        age = _heartbeat_age_ms(engine, now_ms)
        beat = _int(engine.get("heartbeat_ms"))
        if beat is not None and age is not None:
            detail = tr("最后心跳 {time}（{n} 秒前）").format(time=fmt_time(beat, tz), n=age // 1000)
        elif age is not None:  # 只有心跳距今的毫秒数（N6-7）：照样写「N 秒前」
            detail = tr("最后心跳 {n} 秒前").format(n=age // 1000)
        else:
            detail = tr("没有心跳记录")
        banners.append(S.Banner("engine_lost", tr(ENGINE_LOST_BANNER), "danger", detail))
    elif link == "missing":
        banners.append(S.Banner("engine_missing", tr(ENGINE_MISSING_BANNER), "danger", _str(engine.get("reason")) or ""))
    banners = _rescue_banners(state, banners)  # X1 §5.1：开了通道开关时甲′、乙、丙、丁的横幅（未启用、甲：原样）
    return tuple(banners)


ENGINE_LOST_NOTICE = N_("引擎失联，以下是最后一次记录")
ENGINE_MISSING_NOTICE = N_("读不到引擎账本，以下各表可能是空的")


def engine_link_notice(state: Any, *, tz: tzinfo | None = None) -> str | None:
    """外壳放在每页正文最上面的那一行（§6.2 第 2 条）；链路正常（或还不知道）时是 None，页面隐藏这一行。"""
    rescue_notice = rescue_view(state).notice  # X1 §5.1：乙、丙、丁换成通道的那一句（未启用、甲、甲′：照 P4）
    if rescue_notice is not None:
        return rescue_notice
    link = link_of(state)
    if link == "lost":
        beat = _int(engine_of(state).get("heartbeat_ms"))
        text = tr(ENGINE_LOST_NOTICE)
        return tr("{text}（最后心跳 {time}）").format(text=text, time=fmt_time(beat, tz)) if beat is not None else text
    if link == "missing":
        return tr(ENGINE_MISSING_NOTICE)
    return None


def engine_link_bad(state: Any) -> bool:
    """引擎链路不是 ``ok``（失联或读不到账本）：外壳据此给状态条标红、给正文加过期样式（§6.2）。"""
    return link_of(state) in ("lost", "missing")


# ------------------------------------------------------------------ 状态条（§6.3，TV-41）

ENGINE_CHIP_LABELS = {
    "model": N_("生效模型"),
    "gate": N_("开仓闸"),
    "op_locks": N_("操作锁"),
    "engine_mode": N_("引擎模式"),
    "engine_link": N_("引擎心跳"),
    "engine_cycle": N_("最近一轮"),
    "list": N_("选币名单"),
    "heartbeat": N_("内核心跳"),
    "slots": N_("已用名额"),
    "leverage": N_("总杠杆"),
    "engine_selfcheck": N_("引擎自检"),
    "untracked": N_("账户有、引擎没记录"),
    "account": N_("权益 / 可用保证金"),
    "position_mode": N_("持仓模式"),
    "seat": N_("操作席位"),
    "me": N_("当前账号"),
}
ENGINE_STATUS_BAR_FIELDS = tuple(ENGINE_CHIP_LABELS)
ENGINE_CHIP_GROUP_OF = {
    "model": "run", "gate": "run", "op_locks": "run", "engine_mode": "run",
    "engine_link": "data", "engine_cycle": "data", "list": "data", "heartbeat": "data",
    "slots": "risk", "leverage": "risk", "engine_selfcheck": "risk", "untracked": "risk",
    "account": "account", "position_mode": "account", "seat": "account", "me": "account",
}
ENGINE_PRIMARY_CHIPS = frozenset({"gate", "engine_mode", "engine_link", "slots", "leverage", "account", "seat"})
ENGINE_MODE_LABELS = {"dry": N_("演练"), "live": N_("真实")}


def _chip(key: str, text: str, tone: str = "info", detail: str = "") -> S.Chip:
    return S.Chip(key=key, label=tr(ENGINE_CHIP_LABELS[key]), text=text, tone=tone, detail=detail)


def _unknown(key: str, detail: str = "") -> S.Chip:
    return _chip(key, tr("未知"), "unknown", detail)


def _relabel(chip: S.Chip) -> S.Chip:
    """沿用缺省模式生成函数的卡片，标题换成引擎模式字段表里的写法。"""
    return replace(chip, label=tr(ENGINE_CHIP_LABELS[chip.key]))


def _model_chip(state: Mapping, engine: Mapping) -> S.Chip:
    active = _map(state.get("model")).get("active")
    if active is None:
        return _unknown("model")
    text = L.label_of(L.MODEL_LABELS, active)
    if engine.get("model_agrees") is False:
        other = engine.get("model")
        theirs = L.label_of(L.MODEL_LABELS, other) if other is not None else DASH
        return _chip("model", text, "warn", tr("引擎的模型是 {model}，和内核不一致").format(model=theirs))
    return _chip("model", text, "info")


def _gate_chip(state: Mapping, engine: Mapping) -> S.Chip:
    gate = _map(state.get("model")).get("gate")
    if gate is None:
        return _unknown("gate")
    text = L.label_of(L.GATE_LABELS, gate)
    bridge = _map(engine.get("bridge"))
    if bridge.get("settings_ok") is False:
        return _chip("gate", text, "danger", _str(bridge.get("settings_problem")) or tr("设置文件有不合格项"))
    if gate == "running" and engine.get("gate_armed") is not True:
        return _chip("gate", text, "warn", tr("引擎还没有解锁"))
    return _chip("gate", text, "ok" if gate == "running" else "info")


def _engine_mode_chip(engine: Mapping) -> S.Chip:
    mode = engine.get("mode")
    if mode not in ENGINE_MODE_LABELS:
        return _unknown("engine_mode")
    return _chip("engine_mode", tr(ENGINE_MODE_LABELS[mode]), "warn" if mode == "dry" else "danger")


def _engine_link_chip(engine: Mapping, now_ms: int) -> S.Chip:
    link = engine.get("link")
    age = _heartbeat_age_ms(engine, now_ms)
    if link == "ok":
        return _chip("engine_link", fmt_age(age) if age is not None else DASH, "ok")
    if link == "lost":
        text = tr("失联 {span}").format(span=fmt_span(age)) if age is not None else tr("失联")
        return _chip("engine_link", text, "danger")
    if link == "missing":
        return _chip("engine_link", tr("读不到引擎账本"), "danger", _str(engine.get("reason")) or "")
    return _unknown("engine_link")


def _cycle_chip(engine: Mapping, tz: tzinfo | None) -> S.Chip:
    cycle = engine.get("last_cycle")
    if not isinstance(cycle, Mapping):
        return _unknown("engine_cycle", tr("还没有跑过一轮"))
    errors = _int(cycle.get("errors"))
    symbols = _int(cycle.get("symbols"))
    text = tr("{time} · 耗时 {duration} · {symbols} 个币 · 出错 {errors}").format(
        time=fmt_clock(cycle.get("finished_ms"), tz), duration=_seconds(cycle.get("duration_ms")),
        symbols=DASH if symbols is None else symbols, errors=DASH if errors is None else errors)
    cycle_id = cycle.get("cycle_id")
    detail = tr("轮次 {cycle} · 周期 {timeframe}").format(cycle=DASH if cycle_id is None else cycle_id,
                                                     timeframe=_str(cycle.get("timeframe")) or DASH)
    return _chip("engine_cycle", text, "warn" if (errors or 0) > 0 else "ok", detail)


def _list_chip(state: Mapping, now_ms: int, tz: tzinfo | None) -> S.Chip:
    chip = _relabel(S._list_chip(state, now_ms, tz))
    info = _map(state.get("list"))
    reason = _str(info.get("reason"))
    if info.get("valid") is True and reason:
        return replace(chip, tone="warn", detail=tr("名单仍有效，最近一次没拉到（{reason}）").format(reason=reason))
    return chip


def _slots_chip(state: Mapping) -> S.Chip:
    limits = state.get("limits")
    if not isinstance(limits, Mapping):
        return _unknown("slots")
    used, cap = _int(limits.get("used")), _int(limits.get("cap"))
    if used is None or cap is None:
        return _unknown("slots")
    text = f"{used} / {cap}"
    if used >= cap:
        return _chip("slots", text, "danger", tr("名额已用满：不再新开仓"))
    if limits.get("stale") is True:
        return _chip("slots", text, "warn", tr("这是最后一次记录，可能不是当前的"))
    return _chip("slots", text, "ok")


def _leverage_chip(state: Mapping, engine: Mapping) -> S.Chip:
    limits = _map(state.get("limits"))
    leverage = limits.get("leverage")
    text = tr("{leverage} / {cap} 倍").format(leverage=_fixed(leverage, 2), cap=_fixed(limits.get("leverage_cap"), 2))
    if engine.get("leverage_blocked") is True:  # 先判拦截（N6-7）：总杠杆算不出来而在拦截时，不能显示成「未知」
        return _chip("leverage", text, "danger", tr("正在拦截新开仓"))
    if _dec(leverage) is None:
        return _unknown("leverage", tr("引擎还没有算过"))
    if limits.get("stale") is True:
        return _chip("leverage", text, "warn", tr("这是最后一次记录，可能不是当前的"))
    return _chip("leverage", text, "ok")


def selfcheck_failed(engine: Mapping) -> list[str]:
    selfcheck = _map(engine.get("selfcheck"))
    failed = selfcheck.get("failed")
    return [str(name) for name in failed if name is not None] if isinstance(failed, list) else []


SELFCHECK_PENDING = N_("引擎刚启动，自检还没做完")


def _selfcheck_chip(engine: Mapping) -> S.Chip:
    selfcheck = engine.get("selfcheck")
    if not isinstance(selfcheck, Mapping):
        return _unknown("engine_selfcheck")
    ok = selfcheck.get("ok")
    if ok is True:
        return _chip("engine_selfcheck", tr("通过"), "ok")
    if ok is False:
        failed = selfcheck_failed(engine)
        if not failed:  # 没给出哪几项（N6-7）：不写「0 项没过」
            return _chip("engine_selfcheck", tr("自检没过"), "danger")
        return _chip("engine_selfcheck", tr("{n} 项没过").format(n=len(failed)), "danger",
                     tr("没过的项：{names}").format(names=tr("、").join(failed)) if failed else "")
    # ok 为空：failed、items 可能是上一个引擎进程留下的，这时不列（§6.3）
    return _unknown("engine_selfcheck", tr(SELFCHECK_PENDING))


def _untracked_chip(state: Mapping) -> S.Chip:
    external = _int(_map(state.get("counts")).get("external"))
    if external is None:
        return _unknown("untracked")
    if external > 0:
        return _chip("untracked", str(external), "warn", tr("一键全平不会动它，请在 Binance 页面上处理"))
    return _chip("untracked", "0", "ok")


def _account_chip(state: Mapping, now_ms: int) -> S.Chip:
    account = state.get("account")
    if not isinstance(account, Mapping) or account.get("known") is False:
        return _unknown("account", _str(_map(account).get("reason")) or "")
    equity, available = account.get("equity"), account.get("available")
    if equity is None and available is None:
        return _unknown("account")
    text = f"{fmt_money(equity)} / {fmt_money(available)} USDT"
    at_ms = _int(account.get("at_ms"))
    age = fmt_age(now_ms - at_ms) if at_ms is not None else DASH
    if account.get("stale") is True:
        return _chip("account", text, "warn", tr("这是最后一次记录（{age}）").format(age=age))
    return _chip("account", text, "ok", age if at_ms is not None else "")


def _me_chip(state: Mapping) -> S.Chip:
    me = state.get("me")
    if not isinstance(me, Mapping) or _str(me.get("operator")) is None:
        return _unknown("me")
    label = _str(me.get("role_label"))
    text = tr("{operator} · {role}").format(operator=me["operator"], role=label) if label else me["operator"]
    return _chip("me", text, "info")


def build_engine_status_bar(state: Any, link: LinkStatus, *, now_ms: int, fetched_ms: int | None, tz: tzinfo | None = None,
                            env_hint: str | None = None) -> S.StatusBar:
    """引擎模式的常驻状态条（16 项，``ENGINE_STATUS_BAR_FIELDS`` 的顺序）。返回的还是 ``state.StatusBar``、``state.Chip``；
    失联、尚无数据、更新时间的写法和缺省模式相同。``env_hint`` 只为和缺省模式同形，引擎模式的横幅取 ``/state.engine.mode``。"""
    has_data = isinstance(state, Mapping)
    data: Mapping[str, Any] = state if isinstance(state, Mapping) else {}
    engine = engine_of(data)
    stale = link.lost and has_data

    model_chips = {chip.key: chip for chip in S._model_chips(data, now_ms)}
    chips = {
        "model": _model_chip(data, engine) if has_data else _unknown("model"),
        "gate": _gate_chip(data, engine) if has_data else _unknown("gate"),
        "op_locks": _relabel(model_chips["op_locks"]),
        "engine_mode": _engine_mode_chip(engine),
        "engine_link": _engine_link_chip(engine, now_ms),
        "engine_cycle": _cycle_chip(engine, tz) if has_data else _unknown("engine_cycle"),
        "list": _list_chip(data, now_ms, tz),
        "heartbeat": _relabel(S._heartbeat_chip(data, now_ms)),
        "slots": _slots_chip(data),
        "leverage": _leverage_chip(data, engine) if has_data else _unknown("leverage"),
        "engine_selfcheck": _selfcheck_chip(engine),
        "untracked": _untracked_chip(data),
        "account": _account_chip(data, now_ms),
        "position_mode": _relabel(S._mode_chips(data)[0]),
        "seat": _relabel(S._seat_chip(data, now_ms)),
        "me": _me_chip(data),
    }
    chips["engine_link"] = _rescue_link_chip(data, chips["engine_link"], tz=tz)  # X1 §5.1：开了通道开关时的「引擎心跳」一格

    banners: list[S.Banner] = []
    if link.lost:
        detail = link.reason
        if link.lost_since_ms is not None:
            detail = tr("{reason}；已失联 {span}").format(reason=detail, span=fmt_span(now_ms - link.lost_since_ms))
        banners.append(S.Banner("lost", tr(S.LOST_MESSAGE), "danger", detail))
    banners.extend(engine_banners(data, now_ms, tz=tz))

    if not has_data:
        updated = tr("尚无数据")
    elif stale:
        updated = (tr("失联前的数据（更新于 {time}）").format(time=fmt_clock(fetched_ms, tz)) if fetched_ms is not None
                   else tr("失联前的数据"))
    else:
        updated = tr("更新于 {time}").format(time=fmt_clock(fetched_ms, tz)) if fetched_ms is not None else DASH
    return S.StatusBar(banners=tuple(banners), chips=tuple(chips[key] for key in ENGINE_STATUS_BAR_FIELDS), has_data=has_data,
                       stale=stale, updated_text=updated)


# ------------------------------------------------------------------ 风险中心（§6.4 /risk）

# 第二阶段 C-4（OD-06 裁定）：页面写明日亏损、回撤、连续亏损限额「未启用」
RISK_FOOTER = N_("日亏损、回撤、连续亏损限额：未启用（原策略 KB-01）。账户级的限制是总杠杆和名额；系统保护只拦新开仓，不平仓、不撤单")


@dataclass(frozen=True)
class RiskRow:
    label: str
    text: str
    tone: str = "info"


@dataclass(frozen=True)
class RiskBlock:
    key: str  # account / leverage / slots / selfcheck；第二阶段加 margin / holds / exchange / account_config
    title: str
    rows: tuple[RiskRow, ...]
    note: str = ""


def _flag(value: Any, yes: str, no: str) -> tuple[str, str]:
    """三态：真 / 假 / 空（空显示「未知」，不显示「否」）。返回（文字, 色调）。"""
    if value is True:
        return tr(yes), "danger"
    if value is False:
        return tr(no), "ok"
    return tr("未知"), "unknown"


def risk_blocks(state: Any, *, tz: tzinfo | None = None) -> list[RiskBlock]:
    """风险中心：原来的四块（账户、总杠杆、名额、引擎自检），第二阶段在后面追加四块（保证金与敞口、暂停新开的币、
    交易所核对、账户设置（只读）；约定 C-4，见 ``stage2_risk_blocks``）。"""
    data = _map(state)
    engine = engine_of(data)
    account = _map(data.get("account"))
    limits = _map(data.get("limits"))

    known = account.get("known") is not False
    account_rows = (
        RiskRow(tr("权益"), f"{fmt_money(account.get('equity'))} USDT" if known and account.get("equity") is not None else DASH),
        RiskRow(tr("可用保证金"), f"{fmt_money(account.get('available'))} USDT"
                if known and account.get("available") is not None else DASH),
        RiskRow(tr("快照时间"), fmt_time(account.get("at_ms"), tz), "warn" if account.get("stale") is True else "info"),
    )
    account_note = (_str(account.get("reason")) or "") if not known else (
        tr("这是最后一次记录，可能不是当前的") if account.get("stale") is True else "")

    blocked_text, blocked_tone = _flag(engine.get("leverage_blocked"), N_("是，正在拦截新开仓"), N_("否"))
    leverage_rows = (
        RiskRow(tr("现值 / 上限"), tr("{leverage} / {cap} 倍").format(leverage=_fixed(limits.get("leverage"), 2),
                                                                cap=_fixed(limits.get("leverage_cap"), 2))),
        RiskRow(tr("持仓总市值"), f"{fmt_money(engine.get('gross_notional'))} USDT" if engine.get("gross_notional") is not None
                else DASH),
        RiskRow(tr("总资金口径"), f"{fmt_money(engine.get('capital_basis'))} USDT" if engine.get("capital_basis") is not None
                else DASH),
        RiskRow(tr("是否在拦截"), blocked_text, blocked_tone),
    )

    used, cap = _int(limits.get("used")), _int(limits.get("cap"))
    slots_tone = "unknown" if used is None or cap is None else "danger" if used >= cap else "ok"
    slots_rows = (
        RiskRow(tr("已用 / 上限"), f"{used} / {cap}" if used is not None and cap is not None else DASH, slots_tone),
        RiskRow(tr("当日开仓"), str(_int(engine.get("opens_today"))) if _int(engine.get("opens_today")) is not None else DASH),
        RiskRow(tr("当日拦截"), str(_int(engine.get("denials_today"))) if _int(engine.get("denials_today")) is not None else DASH),
    )

    selfcheck = _map(engine.get("selfcheck"))
    ok = selfcheck.get("ok")
    if ok is None:  # 自检还没做完：不逐项列（items 可能是上一个引擎进程留下的）
        check_rows: tuple[RiskRow, ...] = (RiskRow(tr("自检"), tr(SELFCHECK_PENDING), "unknown"),)
    else:
        items = _map(selfcheck.get("items"))
        rows = [RiskRow(str(name), (tr("通过") if _map(item).get("ok") is True else tr("未通过"))
                        + (tr("：{detail}").format(detail=_map(item)["detail"]) if _str(_map(item).get("detail")) else ""),
                        "ok" if _map(item).get("ok") is True else "danger")
                for name, item in items.items()]
        head = RiskRow(tr("自检"), tr("通过") if ok is True else tr("{n} 项没过").format(n=len(selfcheck_failed(engine))),
                       "ok" if ok is True else "danger")
        check_rows = (head, *rows)
    return [
        RiskBlock("account", tr("账户"), account_rows, account_note),
        RiskBlock("leverage", tr("总杠杆"), leverage_rows),
        RiskBlock("slots", tr("名额"), slots_rows),
        RiskBlock("selfcheck", tr("引擎自检"), check_rows),
        *stage2_risk_blocks(data, tz=tz),
    ]


# ------------------------------------------------------------------ 总览的指标卡（§6.4 /）

@dataclass(frozen=True)
class Card:
    key: str
    title: str
    value: str
    sub: str
    tone: str = "info"


def overview_cards(state: Any, *, now_ms: int, tz: tzinfo | None = None) -> list[Card]:
    """引擎模式总览要换上和另加的卡片：当日开仓（换「日亏损余量」）、总杠杆（换「资金利用率」）、已用名额、引擎状态、最近一轮。
    值为空显示「—」，副标题写原因。"""
    data = _map(state)
    engine = engine_of(data)
    limits = _map(data.get("limits"))
    opens, denials = _int(engine.get("opens_today")), _int(engine.get("denials_today"))
    cards = [Card("opens_today", tr("当日开仓"), str(opens) if opens is not None else DASH,
                  tr("当日拦截 {n} 次").format(n=denials) if denials is not None else tr("引擎还没有记录"))]
    leverage = limits.get("leverage")
    blocked = engine.get("leverage_blocked") is True
    cards.append(Card("leverage", tr("总杠杆"), _fixed(leverage, 2) if _dec(leverage) is not None else DASH,
                      tr("正在拦截新开仓") if blocked and _dec(leverage) is None  # 和状态条同一先后（N6-7）
                      else tr("上限 {cap} 倍").format(cap=_fixed(limits.get("leverage_cap"), 2)) if _dec(leverage) is not None
                      else tr("引擎还没有算过"),
                      "danger" if engine.get("leverage_blocked") is True else "info"))
    used, cap = _int(limits.get("used")), _int(limits.get("cap"))
    cards.append(Card("slots", tr("已用名额"), f"{used} / {cap}" if used is not None and cap is not None else DASH,
                      tr("同时持仓币数上限") if used is not None and cap is not None else tr("引擎还没有记录"),
                      "danger" if used is not None and cap is not None and used >= cap else "info"))
    mode = engine.get("mode")
    link_chip = _engine_link_chip(engine, now_ms)
    cards.append(Card("engine", tr("引擎状态"), tr(ENGINE_MODE_LABELS[mode]) if mode in ENGINE_MODE_LABELS else tr("未知"),
                      tr("心跳 {text}").format(text=link_chip.text), link_chip.tone))
    cycle_chip = _cycle_chip(engine, tz)
    cycle = _map(engine.get("last_cycle"))
    cards.append(Card("cycle", tr("最近一轮"), fmt_clock(cycle.get("finished_ms"), tz) if cycle else DASH,
                      cycle_chip.text if cycle else cycle_chip.detail, cycle_chip.tone))
    return cards


# ------------------------------------------------------------------ K 线（§6.4 /kline）

# 周期 → 毫秒（网页可选的八个周期，configdefs.TIMEFRAMES）。candlerun 的 PERIOD_MS、DMR_WINDOW 不动，引擎模式的调用方传这张表
ENGINE_PERIOD_MS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000, "1h": 3_600_000,
                    "2h": 7_200_000, "4h": 14_400_000}
KLINE_NO_DMR = N_("引擎还没有这个币在这个周期上的记录")
KLINE_SHORT = N_("短周期 {tf}")
KLINE_LONG = N_("长周期 {tf}")


def period_ms(tf: str) -> int:
    """一个周期的毫秒数；不是八个周期之一抛 ``KeyError``。"""
    return ENGINE_PERIOD_MS[tf]


def kline_timeframes(state: Any) -> tuple[tuple[str, str], ...]:
    """K 线页的两个周期按钮：（周期, 标题）。取引擎实际拿到的设置；设置还没写给引擎时是空的。"""
    effective = effective_of(state)
    short, long_ = effective.get("timeframe_short"), effective.get("timeframe_long")
    out: list[tuple[str, str]] = []
    if isinstance(short, str) and short in ENGINE_PERIOD_MS:
        out.append((short, tr(KLINE_SHORT).format(tf=short)))
    if isinstance(long_, str) and long_ in ENGINE_PERIOD_MS and long_ != short:
        out.append((long_, tr(KLINE_LONG).format(tf=long_)))
    return tuple(out)


def default_kline_tf(state: Any) -> str | None:
    """进 K 线页时的缺省周期：短周期；设置还没写给引擎时是 None（调用方保留原来的查询）。"""
    frames = kline_timeframes(state)
    return frames[0][0] if frames else None


def dmr_all_null(data: Any) -> bool:
    """``/candles`` 的 ``dmr`` 全是空（或没有）：副图处写 ``KLINE_NO_DMR``。"""
    points = _map(data).get("dmr")
    if not isinstance(points, list):
        return True
    return all(not (isinstance(p, (list, tuple)) and len(p) >= 2 and p[1] is not None) for p in points)


# ------------------------------------------------------------------ 原因码（§6.4 名单页、§6.5 任务页共用）

AVOID_LABELS = {
    "gate_closed": N_("开仓闸已停止"),
    "settings_stale": N_("设置文件过期或不合格"),
    "settings_invalid": N_("设置文件过期或不合格"),
    "self_check_failed": N_("引擎自检没通过"),
    "live_not_confirmed": N_("真实模式没有确认"),
    "list_invalid": N_("名单无效或已过期"),
    "not_in_list": N_("不在当日名单里"),
    "rate_limited": N_("交易所限频中"),
    "no_slot": N_("没有空余名额"),
    "slot_wait_timeout": N_("没有空余名额"),
    "leverage_cap": N_("总杠杆到上限"),
    "leverage_unknown": N_("算不出总杠杆"),
    "timeframe_changed": N_("周期改过，这笔仓平掉之前不新开"),
    "no_market": N_("交易所没有这个合约"),
    "fetch_failed": N_("这一轮没取到 K 线"),
    "strategy_internal": N_("原策略内部出错（看引擎日志）"),
    # 第二阶段（约定 §2.4、§2.8，C-5 第 2 条）：外包层的拒绝原因与交易所拒单
    "exchange_rule": N_("不满足交易所下单规则（最小金额、数量或精度）"),
    "untracked_position": N_("账户里有引擎没记录的同币仓位"),
    "open_hold": N_("该币已暂停新开（见风险中心的暂停表）"),
    "data_stale": N_("这一轮的 K 线过期"),
    "margin_insufficient": N_("可用保证金不足"),
    "leverage_mismatch": N_("交易所杠杆或保证金模式不符合期望值"),
    "guard_error": N_("系统保护检查出错（看引擎日志）"),
    "open_failed": N_("交易所拒绝了开仓单"),
}


def avoid_text(code: Any, *, limit: int | None = 80) -> str:
    """原因码 → 中文；不认识的原样显示（最多 ``limit`` 个字；``None`` 不截断，名单页用）；空 → 空串。"""
    if isinstance(code, str) and code in AVOID_LABELS:
        return tr(AVOID_LABELS[code])
    if code is None or code == "":
        return ""
    return str(code) if limit is None else _clip(str(code), limit)


# ------------------------------------------------------------------ 名单页（§6.4 /watchlist）

WATCHLIST_AVOID_NOTE = N_("只反映最近完成的那一轮")


def watchlist_rows(data: Any, state: Any, *, tz: tzinfo | None = None) -> list[dict]:
    """名单行：先调现成的 ``views.watchlist_rows``，再改两格。顺序就是内核给的顺序（按首次入选时间）。
    「没开仓的原因」换成中文（不认识的码原样）；引擎账本读不到时「是否持仓」显示「—」，不显示「否」。

    第二阶段（C-5 第 2 条）：原因是 ``open_failed`` 时，括号里附内核给的 ``avoid_detail``（≤80 字）；另加四格「本币金额」
    （``notional_usdt``；``per_symbol_effective`` 不为真时，单币种表里有的币写「未生效，按全局」，不显示表里的值，K-S-9）、
    「交易所杠杆」「保证金模式」「暂停」（暂停原因按 ``HOLD_REASON_LABELS``）。旧内核没有这些键时显示「—」。"""
    rows = V.watchlist_rows(data, tz=tz)
    body = _map(data)
    members = _dicts(body.get("members"))
    missing = link_of(state) == "missing"
    per_symbol = body.get("per_symbol_effective") is True
    table = symbol_amounts_of(state)
    out = []
    for row, item in zip(rows, members):
        avoid = item.get("avoid_reason")
        given = isinstance(avoid, str) and bool(avoid)
        row = dict(row)
        row["avoid"] = avoid_text(avoid, limit=None) if given else tr(V.AVOID_NONE)  # 名单页不截断（80 字只用于任务页，N6-7）
        detail = _str(item.get("avoid_detail"))
        if avoid == "open_failed" and detail:
            row["avoid"] = tr("{text}（{tail}）").format(text=row["avoid"], tail=_clip(detail, 80))
        row["avoid_code"] = avoid if given else ""
        row["row_class"] = "dmr-row-warn" if given else ""
        if missing:
            row["held"] = DASH
        row["notional_usdt"] = notional_text(item.get("symbol"), item.get("notional_usdt"), per_symbol, table)
        leverage = _int(item.get("exchange_leverage"))
        row["exchange_leverage"] = f"{leverage}x" if leverage is not None else DASH
        row["margin_mode"] = _code(L.MARGIN_MODE_LABELS, _str(item.get("margin_mode"))) or DASH
        row["open_hold"] = hold_reason_text(item.get("open_hold")) or DASH
        out.append(row)
    return out


# ------------------------------------------------------------------ 逐笔页（§6.4 /trades）

TRADES_ESTIMATE_NOTE = N_("带（估）的盈亏是按平仓时的参考价估算的；真实模式下引擎在下一轮按真实成交补记后变成实际值；演练模式下全部是估算")
ESTIMATE_MARK = N_("（估）")


def trade_rows(data: Any, *, tz: tzinfo | None = None) -> list[dict]:
    """逐笔行：先调现成的 ``tradeviews.trade_rows``，再按原始项改两格。``pnl_is_estimate`` 为真或为空（宁可多标）的行，
    净盈亏后面加「（估）」；内核换算后的平仓原因是「未知」而 ``engine_exit_reason`` 非空时，原因显示引擎的原值。列不变。"""
    rows = T.trade_rows(data, tz=tz)
    items = _dicts(_map(data).get("items"))
    out = []
    for row, item in zip(rows, items):
        row = dict(row)
        # 第二阶段（C-5 第 5 条）：内核算好的 cost_basis 是 actual 的行不加「（估）」，其余照原来的规则
        if item.get("cost_basis") != "actual" and item.get("pnl_is_estimate") is not False:
            row["net"] = row["net"] + tr(ESTIMATE_MARK)
            row["estimated"] = True
        else:
            row["estimated"] = False
        raw_exit = item.get("exit_reason")
        engine_exit = _str(item.get("engine_exit_reason"))
        if isinstance(raw_exit, str) and raw_exit.lower() == "unknown" and engine_exit:
            row["exit_reason"] = engine_exit
        # 第二阶段：手续费、资金费不知道时显示「—」（不是 0）；入场原因是新列的值，旧账本为空时显示「—」（K-C-6）
        if "fee_known" in item and item.get("fee_known") is not True:
            row["fees"] = DASH
        if "funding_known" in item and item.get("funding_known") is not True:
            row["funding"] = DASH
        if "cost_basis" in item and not _str(item.get("entry_reason")):
            row["entry_reason"] = DASH
        out.append(row)
    return out


# ------------------------------------------------------------------ 持仓页（§6.4 /positions）

ENGINE_GROUP_TITLES = {
    "strategy": N_("策略开仓"),
    "takeover": N_("接管"),
    "untracked": N_("账户里有、引擎没有记录"),
    "other": N_("其他引擎持仓"),
}
ENGINE_GROUP_HINTS = {
    "strategy": N_("模型一按 DMR 信号开的仓，由引擎管理和止损"),
    "takeover": N_("账户里手动开的仓，已由引擎接管并挂止损"),
    "untracked": N_("一键全平不会动它，请在 Binance 页面上处理"),
    "other": N_("引擎记录的持仓，归属不在已知取值内，原样列出"),
}
ENGINE_ROW_ACTIONS = ("partial_close", "close_one")
STOP_PLACED = N_("止损单已挂")
STOP_NOT_PLACED = N_("未挂")
STOP_PENDING_TEXT = N_("未挂（开仓满 6 根 K 线后才挂）")
POSITION_CHANGED = N_("持仓已变化，已刷新")


@dataclass(frozen=True)
class EnginePositionGroup:
    key: str  # strategy / takeover / untracked / other
    title: str
    hint: str
    rows: tuple[dict, ...]
    actions: tuple[str, ...]  # 行内按钮；「账户里有、引擎没有记录」一组没有任何按钮


def _engine_row(row: dict, raw: Mapping[str, Any] | None) -> dict:
    row = dict(row)
    if raw is None:
        return row
    protection = raw.get("protection_state")
    if protection == "system":
        row["protection"] = tr(STOP_PLACED)
    elif protection == "none":
        row["protection"] = tr(STOP_NOT_PLACED)
    if raw.get("stop_price") is None:
        row["stop"] = tr(STOP_PENDING_TEXT)
    # 第二阶段（C-5 第 1 条、R-21 ③）：保证金模式、交易所数量两列（持仓行扩展列；空显示「—」，数量不一致时警示色）
    row["margin_mode_text"] = _code(L.MARGIN_MODE_LABELS, _str(raw.get("margin_mode"))) or DASH
    row["exchange_qty"] = fmt_number(raw.get("exchange_qty"))
    row["exchange_qty_warn"] = raw.get("consistent") is False
    return row


def engine_position_groups(registered: Any, external: Any, *, tz: tzinfo | None = None) -> list[EnginePositionGroup]:
    """持仓三组：策略开仓、接管、账户里有而引擎没有记录。调现成的 ``views.group_positions``（不改），取其中的组换上
    引擎模式的标题和说明。``/positions/external`` 的全部行（落在「待确认」「外部」两组）合并成第三组。
    登记的持仓若落在别的组（归属不在已知取值内），另列一组「其他引擎持仓」（只在有行时出现）：引擎记录的仓一行都不藏。"""
    by_id: dict[Any, Mapping[str, Any]] = {}
    duplicated: set[Any] = set()
    for item in _dicts(registered):
        key = item.get("id")
        try:
            if key in by_id:
                duplicated.add(key)
            by_id[key] = item
        except TypeError:  # 不可哈希的编号按坏数据处理
            continue
    own = {g.key: g for g in V.group_positions(registered, None, tz=tz)}
    theirs = {g.key: g for g in V.group_positions(None, external, tz=tz)}

    def rows_of(*groups: V.PositionGroup) -> tuple[dict, ...]:
        out = []
        for group in groups:
            for row in group.rows:
                key = row.get("id")
                try:
                    raw = None if key in duplicated else by_id.get(key)
                except TypeError:
                    raw = None
                out.append(_engine_row(row, raw))
        return tuple(out)

    def group(key: str, rows: tuple[dict, ...], actions: tuple[str, ...]) -> EnginePositionGroup:
        return EnginePositionGroup(key, tr(ENGINE_GROUP_TITLES[key]), tr(ENGINE_GROUP_HINTS[key]), rows, actions)

    groups = [
        group("strategy", rows_of(own["strategy"]), ENGINE_ROW_ACTIONS),
        group("takeover", rows_of(own["takeover"]), ENGINE_ROW_ACTIONS),
        group("untracked", tuple(dict(r) for r in (*theirs["pending"].rows, *theirs["external"].rows)), ()),
    ]
    others = rows_of(*(own[k] for k in ("mixed", "ai", "other", "pending", "external")))
    if others:
        groups.append(group("other", others, ENGINE_ROW_ACTIONS))
    return groups


def engine_position_columns(group_key: str) -> list[dict[str, Any]]:
    """引擎模式的列：取 ``grids.position_columns`` 的结果（不改 grids）。登记的持仓用登记仓的列、末尾加一列「来源备注」
    （字段 ``note``，内核原文如「引擎 short 程序 · 周期 30m/2h」）；第三组用外部仓的列（本来就有来源备注）。"""
    if group_key == "untracked":
        return G.position_columns("external")
    columns = G.position_columns("strategy")
    # 第二阶段（C-5 第 1 条、R-21 ③）：「杠杆」「强平价」已在登记仓的列里；只补「保证金模式」「交易所数量」两列，插在来源备注之前，
    # 来源备注仍是最后一列（tests/console/test_console_engineviews.py 钉住）
    columns.extend({**column, "headerName": tr(column["headerName"])} for column in ENGINE_POSITION_EXTRA_COLUMNS)
    note = next((dict(c) for c in G.position_columns("external") if c.get("field") == "note"), None)
    if note is not None and not any(c.get("field") == "note" for c in columns):
        columns.append(note)
    return columns


# 第二阶段：持仓页补的两列。JS 是常量（只读行里预先算好的布尔字段），绝不拼进内核数据
EXCHANGE_QTY_WARN_JS = "params => params.data && params.data.exchange_qty_warn ? 'dmr-warn-text dmr-status-warn' : ''"
ENGINE_POSITION_EXTRA_COLUMNS = (
    {"field": "margin_mode_text", "headerName": N_("保证金模式"), "width": 104},
    {"field": "exchange_qty", "headerName": N_("交易所数量"), "width": 112, ":cellClass": EXCHANGE_QTY_WARN_JS,
     **G.RIGHT_KEEP_CELL_CLASS},
)


def engine_position_kpis(registered: Any, external: Any) -> list[Card]:
    """持仓页顶部的数字卡：引擎持仓数、账户有而引擎没记录的数、未挂止损的数。"""
    held = [i for i in _dicts(registered) if i.get("status") != "closed"]
    untracked = [i for i in _dicts(external) if i.get("status") != "closed"]
    unprotected = [i for i in held if i.get("stop_price") is None or i.get("protection_state") == "none"]
    return [
        Card("engine_positions", tr("引擎持仓"), str(len(held)), tr("引擎账本里记录的持仓")),
        Card("untracked", tr("账户有、引擎没记录"), str(len(untracked)), tr("一键全平不会动它，请在 Binance 页面上处理"),
             "warn" if untracked else "ok"),
        Card("no_stop", tr("未挂止损"), str(len(unprotected)), tr("开仓满 6 根 K 线后才挂"), "danger" if unprotected else "ok"),
    ]


# ------------------------------------------------------------------ 策略页（§6.4 /strategy）

ENGINE_MODEL_TAGLINES = {"m1": N_("按 DMR 信号自动开仓"), "m2": N_("接管手动开的仓"), "m3": N_("引擎模式不支持")}
ENGINE_MODEL_DESCRIPTIONS = {
    "m1": N_("对名单里的币按原策略的 DMR 信号自动开仓、止损、平仓"),
    "m2": N_("不自动开仓，接管账户里手动开的仓并挂止损"),
    "m3": N_("引擎模式不支持"),
}
# 源头：REPO/bit/config/bit_config.py 的 FIRST_DMR_6_PERIOD = 6（长周期，判断趋势）、FIRST_DMR_12_PERIOD = 12（短周期，出信号）
ENGINE_DMR_PERIODS = (6, 12)
# 源头：bit_config.py 的 CORRECTION_SEQUENCES_CONFIG（长短周期都在网页可选范围内的五组）；键是（长周期, 短周期）。
# 改 bit_config.py 的 DMR 周期或纠错序列表之后，要同步改这两个常量（tests/console/test_console_engineviews.py 按文本核对）
ENGINE_CORRECTION_THRESHOLDS = {
    ("4h", "1h"): "0.0005",
    ("1h", "15m"): "0.0005",
    ("2h", "30m"): "0.0005",
    ("15m", "5m"): "0.0003",
    ("5m", "1m"): "0.0001",
}
STRATEGY_NOT_WRITTEN = N_("设置还没有写给引擎")
STRATEGY_DMR_TEXT = N_("长周期用 DMR {long}（判断趋势），短周期用 DMR {short}（出信号）")
STRATEGY_THRESHOLD_OTHER = N_("这一组周期不在原策略的纠错序列表里，阈值由原策略按最接近的序列折算（基准 0.0005），"
                              "具体数值以 bit/config/bit_config.py 为准")
STRATEGY_FIXED_NOTE = N_("DMR 周期、纠错阈值、止损参数在 bit/config/bit_config.py 里定档，网页上不能改")


@dataclass(frozen=True)
class ParamRow:
    key: str
    label: str
    text: str


def correction_threshold_text(long_tf: Any, short_tf: Any) -> str:
    value = ENGINE_CORRECTION_THRESHOLDS.get((long_tf, short_tf)) if isinstance(long_tf, str) and isinstance(short_tf, str) else None
    return value if value is not None else tr(STRATEGY_THRESHOLD_OTHER)


def engine_strategy_params(state: Any) -> list[ParamRow]:
    """策略页「当前参数」：短周期、长周期、单笔金额取引擎实际拿到的值；DMR 周期、纠错阈值是控制台常量；最后一行固定说明。"""
    effective = effective_of(state)
    missing = tr(STRATEGY_NOT_WRITTEN)
    short, long_ = effective.get("timeframe_short"), effective.get("timeframe_long")
    notional = effective.get("trade_notional_usdt")
    rows = [
        ParamRow("timeframe_short", tr("短周期"), short if isinstance(short, str) and short else missing),
        ParamRow("timeframe_long", tr("长周期"), long_ if isinstance(long_, str) and long_ else missing),
        ParamRow("trade_notional_usdt", tr("单笔金额"),
                 f"{fmt_number(notional)} USDT" if _dec(notional) is not None else missing),
        ParamRow("dmr_periods", tr("DMR 周期"), tr(STRATEGY_DMR_TEXT).format(long=ENGINE_DMR_PERIODS[0], short=ENGINE_DMR_PERIODS[1])),
        ParamRow("correction_threshold", tr("纠错阈值"),
                 correction_threshold_text(long_, short) if effective else missing),
        ParamRow("note", tr("说明"), tr(STRATEGY_FIXED_NOTE)),
    ]
    return rows


# ------------------------------------------------------------------ 设置页（§6.4 /settings）

ROLE_DEVELOPER = "developer"
ROLE_INVESTOR = "investor"
ENGINE_GROUP = "引擎"  # 内核 /config 的组名原文（代码值），不翻译；这一组排最前
DEVELOPER_ONLY = N_("只有项目总开发师能改")
LIVE_CONFIRM_KEY = "engine_live_confirm"
LIVE_CONFIRM_WARNING = N_("不要把它当暂停开关：要暂停新开仓请按『停止』")


def effective_role(state: Any) -> str:
    """当前账号的生效角色（``/state.me.role``）：只有恰好是 ``developer`` 才是项目总开发师，其余一律按投资人。
    只用来置灰（提示），权限由内核强制。"""
    role = _map(_map(state).get("me")).get("role")
    return ROLE_DEVELOPER if role == ROLE_DEVELOPER else ROLE_INVESTOR


def same_value(value: Any, effective: Any) -> bool:
    """配置值和引擎用的值算不算相同：都是空算相同；一边空一边不空算不同；两边都能转成数就按数值比（``"10"`` 和 ``10.0``
    相同）；否则按文字比（布尔按「是 / 否」比，不和数混比）。"""
    if value is None and effective is None:
        return True
    if value is None or effective is None:
        return False
    if isinstance(value, Mapping) and isinstance(effective, Mapping):  # 第二阶段 C-1 第 4 条：单币种表按键集合与金额比
        if set(value) != set(effective):
            return False
        return all(_dec(value[key]) is not None and _dec(value[key]) == _dec(effective[key]) for key in value)
    if isinstance(value, Mapping) or isinstance(effective, Mapping):
        return False
    if isinstance(value, bool) or isinstance(effective, bool):
        return isinstance(value, bool) and isinstance(effective, bool) and value == effective
    left, right = _dec(value), _dec(effective)
    if left is not None and right is not None:
        return left == right
    return str(value) == str(effective)


def engine_config_groups(items: Any, *, role: str) -> list[C.ConfigGroup]:
    """引擎模式的设置分组：只留 ``engine_used`` 为真的项，「引擎」一组排最前，其余按内核给的顺序。
    每行在现有字段之外填上 ``engine_used``、``editable_by``、``nullable``、``effective_text``、``differs``：
    当前角色不在 ``editable_by`` 里就不可编辑，并写「只有项目总开发师能改」；``effective`` 为空不标黄、显示占位。"""
    kept: list[Mapping[str, Any]] = [raw for raw in items if isinstance(raw, Mapping) and raw.get("engine_used") is True] \
        if isinstance(items, (list, tuple)) else []
    groups = C.config_groups(kept)
    raw_of = {raw.get("key"): raw for raw in kept if isinstance(raw.get("key"), str)}
    out: list[C.ConfigGroup] = []
    for group in groups:
        rows = []
        for row in group.rows:
            raw = raw_of.get(row.key, {})
            given = raw.get("editable_by")
            # 内核没给（或给了空表）按配置定义的缺省 ("developer",)；只影响置灰，权限由内核强制
            editable_by = tuple(str(r) for r in given) if isinstance(given, list) and given else (ROLE_DEVELOPER,)
            effective = raw.get("effective")
            allowed = role in editable_by
            nullable = raw.get("nullable") is True
            # 第二阶段 C-1 第 5 条：可空的布尔项（engine_expected_multi_assets）的空值写「未设（只记录）」，与「否」区分
            value_text = C.format_value(row.value, nullable_bool=True) if nullable and row.kind == "bool" else row.value_text
            rows.append(replace(
                row, engine_used=True, editable_by=editable_by, nullable=nullable, value_text=value_text,
                effective_text=C.format_value(effective) if effective is not None else DASH,
                differs=effective is not None and not same_value(row.value, effective),
                editable=row.editable and allowed,
                readonly_note=row.readonly_note if allowed else tr(DEVELOPER_ONLY)))
        out.append(C.ConfigGroup(group.name, tuple(rows)))
    out.sort(key=lambda g: 0 if g.name == ENGINE_GROUP else 1)  # 稳定排序：其余组保持内核给的顺序
    return out


def live_confirm_needs_reauth(row: C.ConfigRow, value: Any) -> bool:
    """「真实模式确认」由否改是：先弹口令框调 ``/auth/reauth``，成功后再提交（内核另有强制）。"""
    return row.key == LIVE_CONFIRM_KEY and value is True and row.value is not True


# ------------------------------------------------------------------ 多币种任务页（§6.5 /tasks）

SIGNAL_LABELS = {"LONG": N_("做多"), "SHORT": N_("做空"), "CLOSE_LONG": N_("平多"), "CLOSE_SHORT": N_("平空")}
SOURCE_LABELS = {"cross": N_("过零"), "correction": N_("纠错")}
TREND_LABELS = {"BULLISH": N_("偏多"), "BEARISH": N_("偏空"), "NEUTRAL": N_("中性")}
ACTION_LABELS = {"open": N_("开仓"), "close": N_("平仓"), "reverse": N_("反手"), "stop_close": N_("止损平仓"), "claim": N_("接管"),
                 "none": N_("无"), "error": N_("出错"), "skipped": N_("本轮跳过")}
TASK_STATUS_HELD = N_("持仓中（{side}）")
TASK_STATUS_OUT = N_("已出名单仍持仓")
TASK_STATUS_ERROR = N_("本轮出错")
TASK_STATUS_WAITING = N_("等待信号")
TASK_STATUS_NEVER = N_("还没有处理过")
TASK_TWO_SIDES_NOTE = N_("一个币两个方向都有持仓时，这一行只显示其中一笔；以持仓页为准")
SIDE_SHORT_LABELS = {"LONG": N_("多"), "SHORT": N_("空"), "long": N_("多"), "short": N_("空")}


def _code(table: Mapping[str, str], code: Any) -> str:
    """代码 → 中文；空 → 空串；不认识的原样显示。"""
    if code is None or code == "":
        return ""
    return L.label_of(table, code)


def _dmr(value: Any) -> str:
    return _fixed(value, 4)


def signal_text(last: Mapping[str, Any]) -> str:
    signal = _code(SIGNAL_LABELS, last.get("signal")) or tr("无")
    source = _code(SOURCE_LABELS, last.get("source"))
    return tr("{signal} · {source}").format(signal=signal, source=source) if source else signal


def action_text(last: Mapping[str, Any]) -> str:
    action = last.get("action")
    # 第二阶段（§2.5）：symbol_cycle.action 的新取值 open_failed（这一次唯一做过的事是一次失败的开仓），文字同原因码，后面附错误
    text = avoid_text(action) if action == "open_failed" else (_code(ACTION_LABELS, action) or DASH)
    extra = []
    if last.get("permit") == "denied":
        reason = avoid_text(last.get("permit_reason"))
        if reason:
            extra.append(reason)
    if action in ("error", "skipped", "open_failed"):
        reason = avoid_text(last.get("error"))
        if reason:
            extra.append(reason)
    return tr("{action}：{reason}").format(action=text, reason=tr("；").join(extra)) if extra else text


def _task_status(item: Mapping[str, Any]) -> str:
    last = item.get("last")
    position = _map(item.get("position"))
    side = position.get("side")
    if item.get("held") is True and _str(side):
        return tr(TASK_STATUS_HELD).format(side=_code(SIDE_SHORT_LABELS, side))
    if item.get("held") is True and item.get("in_list") is not True:
        return tr(TASK_STATUS_OUT)
    if not isinstance(last, Mapping):
        return tr(TASK_STATUS_NEVER)
    if last.get("action") == "error":
        return tr(TASK_STATUS_ERROR)
    return tr(TASK_STATUS_WAITING)


def _cycle_fields(last: Mapping[str, Any]) -> dict[str, str]:
    """一轮记录的各列（任务行和详情里「最近若干轮」共用）。"""
    if not last:
        return {"short_dmr": DASH, "long_dmr": DASH, "signal": DASH, "action": DASH, "fetch_delay": DASH, "duration": DASH}
    prev, cur = last.get("prev_dmr"), last.get("dmr")
    short = DASH if prev is None and cur is None else f"{_dmr(prev)} → {_dmr(cur)}"
    long_dmr = _dmr(last.get("long_dmr"))
    trend = _code(TREND_LABELS, last.get("long_trend"))
    return {
        "short_dmr": short,
        "long_dmr": tr("{dmr} · {trend}").format(dmr=long_dmr, trend=trend) if trend else long_dmr,
        "signal": signal_text(last),
        "action": action_text(last),
        "fetch_delay": _seconds(last.get("fetch_delay_ms")),
        "duration": _seconds(last.get("duration_ms")),
    }


def task_summary(data: Any, *, tz: tzinfo | None = None) -> str:
    """任务页上方的一行摘要（最近一轮）；还没有跑过一轮时写明。"""
    cycle = _map(_map(data).get("cycle"))
    if not cycle:
        return tr("还没有跑过一轮")
    def num(key: str) -> str:
        value = _int(cycle.get(key))
        return DASH if value is None else str(value)
    return tr("最近一轮 {time} · 周期 {timeframe} · 耗时 {duration} · {symbols} 个币（正常 {ok} / 出错 {errors} / 跳过 {skipped}）"
              " · 开仓 {opens} · 平仓 {closes} · 设置版本 {version}").format(
        time=fmt_time(cycle.get("finished_ms") or cycle.get("trigger_ms"), tz), timeframe=_str(cycle.get("timeframe")) or DASH,
        duration=_seconds(cycle.get("duration_ms")), symbols=num("symbols"), ok=num("ok"), errors=num("errors"),
        skipped=num("skipped"), opens=num("opens"), closes=num("closes"), version=num("settings_version"))


def task_rows(data: Any, *, tz: tzinfo | None = None, state: Any = None) -> list[dict]:
    """任务页的表：一行一个币，顺序就是接口给的顺序。名次 = 名单内的行号（不在名单的行显示「—」）。

    第二阶段（C-5 第 3 条、R-21 ②）：另加「本币金额」「暂停」两格。``state`` 是 ``/state``（任务页传 ``controller.state``）：
    ``/state.engine.capabilities`` 不含 ``per_symbol_notional``（与内核 ``per_symbol_effective`` 同一判法）时，单币种表里有的币
    「本币金额」写「未生效，按全局」，不显示表里的值（K-S-9）。"""
    body = _map(data)
    current = _map(body.get("cycle")).get("cycle_id")
    per_symbol = per_symbol_effective(state)
    table = symbol_amounts_of(state)
    rows = []
    rank = 0
    for item in _dicts(body.get("items")):
        in_list = item.get("in_list") is True
        if in_list:
            rank += 1
        last = _map(item.get("last"))
        position = item.get("position")
        pos = _map(position)
        has_position = isinstance(position, Mapping)
        stop_on = pos.get("stop_on_exchange")
        row = {
            "symbol": _str(item.get("symbol")) or DASH,
            "first_selected": fmt_time(item.get("first_selected_ms"), tz),
            "rank": str(rank) if in_list else DASH,
            "status": _task_status(item),
            **_cycle_fields(last),
            "stop_price": fmt_number(pos.get("stop_price")) if has_position else DASH,
            "stop_order": (tr("已挂") if stop_on is True else tr("未挂") if stop_on is False else DASH) if has_position else DASH,
            "stop_cycle": str(_int(pos.get("stop_cycle"))) if has_position and _int(pos.get("stop_cycle")) is not None else DASH,
            "cycle_note": "",
            "error": last.get("action") == "error",
            "notional": notional_text(item.get("symbol"), item.get("notional_usdt"), per_symbol, table),
            "open_hold": hold_reason_text(item.get("open_hold")) or DASH,
        }
        cycle_id = last.get("cycle_id")
        if last and cycle_id is not None and current is not None and cycle_id != current:
            row["cycle_note"] = tr("第 {n} 轮的记录").format(n=cycle_id)
        rows.append(row)
    return rows


@dataclass(frozen=True)
class TaskDetail:
    symbol: str
    cycles: tuple[dict, ...]
    orders: tuple[dict, ...]
    gate_events: tuple[dict, ...]


def task_detail(data: Any, *, tz: tzinfo | None = None) -> TaskDetail:
    """点开一行（``GET /engine/symbols/{symbol}?cycles=20``）：最近若干轮、这个币的下单记录、拦截记录。"""
    body = _map(data)
    cycles = []
    for item in _dicts(body.get("cycles")):
        cycles.append({"cycle_id": str(item.get("cycle_id", DASH)) if item.get("cycle_id") is not None else DASH,
                       "time": fmt_time(item.get("started_ms"), tz), **_cycle_fields(item)})
    events = [{"time": fmt_time(e.get("ts_ms"), tz), "reason": avoid_text(e.get("reason")) or DASH,
               "detail": _clip(str(e.get("detail"))) if e.get("detail") not in (None, "") else DASH}
              for e in _dicts(body.get("gate_events"))]
    return TaskDetail(symbol=_str(body.get("symbol")) or DASH, cycles=tuple(cycles),
                      orders=tuple(order_rows({"system": body.get("orders")}, tz=tz)), gate_events=tuple(events))


# ------------------------------------------------------------------ 订单成交页（§6.4 /orders）

ORDER_KIND_LABELS = {"open": N_("开仓"), "close": N_("平仓"), "stop_place": N_("挂止损"), "stop_cancel": N_("撤止损")}
ORDER_STATE_LABELS = {"FILLED": N_("已执行"), "REJECTED": N_("失败"), "ACKNOWLEDGED": N_("已挂"), "CANCELLED": N_("已撤")}
ORDER_MODE_DRY = N_("演练")
ORDER_MODE_LIVE = N_("真实")
FILLS_DRY_NOTE = N_("演练模式不查成交；真实模式下引擎在下单后的下一轮补记")
TRADE_SIDE_LABELS = {"BUY": N_("买入"), "SELL": N_("卖出")}


def _order_mode(raw_status: Any) -> str:
    """``raw_status`` 是引擎账本的 ``result`` 原值（``ok``、``failed``、``dry``；有错误时是「result: error」）。"""
    if not isinstance(raw_status, str) or not raw_status:
        return DASH
    head = raw_status.split(":", 1)[0].strip()
    if head == "dry":
        return tr(ORDER_MODE_DRY)
    if head in ("ok", "failed"):
        return tr(ORDER_MODE_LIVE)
    return DASH


def _order_reason(raw_status: Any) -> str:
    if isinstance(raw_status, str) and ":" in raw_status:
        reason = raw_status.split(":", 1)[1].strip()
        return _clip(reason) if reason else DASH
    return DASH


def order_rows(data: Any, *, tz: tzinfo | None = None) -> list[dict]:
    """订单页签：``GET /orders`` 的 ``system``（引擎最近的下单记录，新的在前）。方向、数量、币种都可能是空（撤止损的记录），
    显示「—」。列：时间、币种、方向、类别、原因、数量、参考价、结果、客户端订单号（N6-2）、演练 / 真实。"""
    rows = []
    for item in _dicts(_map(data).get("system")):
        position_side = item.get("position_side")
        price = item.get("trigger_price") if item.get("trigger_price") is not None else item.get("avg_price")
        rows.append({
            "time": fmt_time(item.get("sent_ms"), tz),
            "symbol": _str(item.get("symbol")) or DASH,
            "side": L.label_of(L.SIDE_LABELS, position_side) if position_side is not None else DASH,
            "kind": _code(ORDER_KIND_LABELS, item.get("kind")) or DASH,
            "reason": _order_reason(item.get("raw_status")),
            "qty": fmt_number(item.get("qty")),
            "price": fmt_number(price),
            "result": _code(ORDER_STATE_LABELS, item.get("state")) or DASH,
            "order_id": _str(item.get("client_order_id")) or DASH,
            "mode": _order_mode(item.get("raw_status")),
            "failed": item.get("state") == "REJECTED",
            # 第二阶段（C-5 第 4 条）：订单页引擎模式另拼三列（ORDER_ENGINE_COLUMNS）；旧内核没有这些键时显示「—」
            "ref_price": fmt_number(item.get("ref_price")),
            "avg_price": fmt_number(item.get("avg_price")),
            "exchange_order_id": (str(item.get("exchange_order_id")) if item.get("exchange_order_id") not in (None, "")
                                  else DASH),
        })
    return rows


def algo_rows(data: Any, *, tz: tzinfo | None = None) -> list[dict]:
    """「交易所上的止损单」小表：``GET /orders`` 的 ``exchange_algo``。"""
    return [{"symbol": _str(i.get("symbol")) or DASH,
             "side": L.label_of(L.SIDE_LABELS, i.get("position_side")) if i.get("position_side") is not None else DASH,
             "trigger_price": fmt_number(i.get("trigger_price")), "qty": fmt_number(i.get("qty")),
             "algo_id": str(i.get("algo_id")) if i.get("algo_id") not in (None, "") else DASH,
             "updated": fmt_time(i.get("updated_ms"), tz)}
            for i in _dicts(_map(data).get("exchange_algo"))]


def fill_rows(data: Any, *, tz: tzinfo | None = None) -> list[dict]:
    """成交页签：``GET /engine/fills`` 的 ``items``（成交回补得到的真实成交）。演练模式下是空的（页面写 ``FILLS_DRY_NOTE``）。"""
    rows = []
    for item in _dicts(_map(data).get("items")):
        fee = fmt_number(item.get("fee"))
        asset = _str(item.get("fee_asset"))
        rows.append({
            "time": fmt_time(item.get("ts_ms"), tz),
            "symbol": _str(item.get("symbol")) or DASH,
            "side": _code(TRADE_SIDE_LABELS, item.get("side")) or DASH,
            "position_side": L.label_of(L.SIDE_LABELS, item.get("position_side")) if item.get("position_side") is not None else DASH,
            "qty": fmt_number(item.get("qty")),
            "price": fmt_number(item.get("price")),
            "fee": f"{fee} {asset}" if asset and fee != DASH else fee,
            "realized_pnl": fmt_number(item.get("realized_pnl")),
            "order_id": _str(item.get("exchange_order_id")) or DASH,
            "trade_id": str(item.get("exchange_trade_id")) if item.get("exchange_trade_id") not in (None, "") else DASH,
        })
    return rows


# ------------------------------------------------------------------ 操作结果（§6.6）

OP_RUNNING_TEXT = N_("指令已交给引擎，进行中……")
OP_STILL_RUNNING = N_("还在等引擎处理，请稍后到操作日志看结果")
OP_UNKNOWN_TEXT = N_("结果未知：请到持仓页和 Binance 页面核对")
CLOSE_ALL_WARNED = N_("引擎已执行，但带有警告，请到持仓页和 Binance 页面核对")
WARNING_UNREADABLE = N_("平完之后没能读到账户持仓：账户里有没有引擎没记录的仓，不知道")
WARNING_REMAINDER = N_("{symbol} 下了平仓单，交易所上还剩 {qty}")
NO_ENGINE_RECORD = N_("账户里有、引擎没有记录：没有动它，请在 Binance 页面处理")
REMAINDER_DETAIL = N_("交易所上还剩 {qty}")
SWITCH_RUNNING_TEXT = N_("切换进行中：等引擎回执")
SWITCH_UNKNOWN_TEXT = N_("切换结果未知：引擎的模型可能已经变了，请看状态条的『生效模型』一格和操作日志")
_REMAINDER = re.compile(r"^\s*(?P<symbol>[^:]*?)\s*:\s*exchange_remainder_untracked\s+(?P<qty>\S+)\s*$")


def result_warnings(result: Any) -> list[str]:
    """结果里的 ``warnings``（引擎原文，不翻译），逐条成字符串；没有是空表。"""
    warnings = _map(result).get("warnings")
    return [str(w) for w in warnings if w not in (None, "")] if isinstance(warnings, list) else []


def warning_text(warning: str) -> str:
    """一键全平的警告：两种换成中文，其余原样。"""
    if warning == "account_positions_unreadable":
        return tr(WARNING_UNREADABLE)
    if "exchange_remainder_untracked" in warning:
        found = _REMAINDER.match(warning)
        if found and found.group("symbol"):
            return tr(WARNING_REMAINDER).format(symbol=found.group("symbol"), qty=found.group("qty"))
    return warning


@dataclass(frozen=True)
class OpEnding:
    text: str
    tone: str  # ok / warn / danger / unknown / info
    warnings: tuple[str, ...] = ()
    done: bool = True  # False：还在进行中（弹窗继续轮询）


def close_result(op: str, status: str, result: Any) -> OpEnding:
    """「部分平仓」（``op == "partial_close"``）和「平掉此仓」（``"close_one"``）的结果文字（§6.6 的表）。
    只看 ``position_closed``、``remaining_amount`` 和 ``outcome``；``intent_id``、``filled_qty`` 不显示。"""
    data = _map(result)
    if status in ENGINE_RUNNING_STATUSES:
        return OpEnding(tr(OP_RUNNING_TEXT), "info", done=False)
    if status == "succeeded":
        closed = data.get("position_closed")
        warnings = tuple(result_warnings(data))
        tone = "warn" if warnings else "ok"
        if closed is False and op == "partial_close":
            text = tr("已部分平仓，剩余 {qty}").format(qty=fmt_number(data.get("remaining_amount")))
        elif closed is True:
            if op == "partial_close":
                text = tr("已全部平掉")
            elif data.get("outcome") == "closed_externally":
                text = tr("这笔仓已经不在了")
            else:
                text = tr("已平仓")
        else:
            text = tr("已执行，请到持仓页核对")
        return OpEnding(text, tone, warnings)
    if status in ("partial", "failed", "rejected"):
        return OpEnding(_str(data.get("message")) or _str(data.get("reason")) or status, "danger")
    if status in ("unknown", "aborted"):
        tail = _str(data.get("message")) or _str(data.get("reason"))
        text = tr(OP_UNKNOWN_TEXT)
        return OpEnding(tr("{text}（{tail}）").format(text=text, tail=tail) if tail else text, "unknown")
    return OpEnding(_str(data.get("message")) or status or tr("未知"), "unknown")


def close_still_running() -> OpEnding:
    """轮询满 ``ENGINE_POLL_LIMIT_S`` 秒还在进行中。"""
    return OpEnding(tr(OP_STILL_RUNNING), "unknown")


def close_all_rows(items: Any) -> list[dict]:
    """一键全平的逐仓结果行：先调现成的 ``operations.per_position_rows``（不改），再改说明：剩余数量不是 0 也不是空时写
    「交易所上还剩 {数量}」；说明是 ``no_engine_record`` 的行写「账户里有、引擎没有记录……」。行键照旧不依赖 ``position_id``。"""
    rows = O.per_position_rows(items)
    raws = items if isinstance(items, list) else []
    out = []
    for row, raw in zip(rows, raws):
        raw = _map(raw)
        row = dict(row)
        notes = []
        if raw.get("detail") == "no_engine_record" or raw.get("reason") == "no_engine_record":
            notes.append(tr(NO_ENGINE_RECORD))
        elif row["detail"]:
            notes.append(row["detail"])
        left = _dec(raw.get("remaining_amount"))
        if left is not None and left != 0:
            notes.append(tr(REMAINDER_DETAIL).format(qty=fmt_number(raw.get("remaining_amount"))))
        row["detail"] = tr("；").join(notes)
        out.append(row)
    return out


def close_all_ending(status: str, result: Any) -> OpEnding | None:
    """一键全平成功但带警告：用警示色写收尾文字，下面逐条列警告（两种换成中文）。成功且没有警告、或不是成功：None（照旧）。"""
    if status != "succeeded":
        return None
    warnings = result_warnings(result)
    if not warnings:
        return None
    return OpEnding(tr(CLOSE_ALL_WARNED), "warn", tuple(warning_text(w) for w in warnings))


def switch_unknown(result: Any) -> OpEnding | None:
    """切换弹窗：``result.status == "unknown"`` 时不说「已切换」，改说结果未知（色调按未知）；别的情况 None（照旧）。"""
    data = _map(result)
    if data.get("status") != "unknown":
        return None
    reason = _str(data.get("reason")) or _str(data.get("message"))
    text = tr(SWITCH_UNKNOWN_TEXT)
    return OpEnding(tr("{text}（{tail}）").format(text=text, tail=reason) if reason else text, "unknown")


# ------------------------------------------------------------------ 页面用的表格列、模型卡（P4 C2 层）
# 表格行仍由上面的函数生成；这里只给出列定义和小的组装，页面只摆元素。列头是源文（N_），``table_columns`` 按当前语言给出。

TASK_COLUMNS = (
    ("symbol", N_("币种")), ("first_selected", N_("首次入选时间")), ("rank", N_("名次")), ("status", N_("状态")),
    ("short_dmr", N_("短周期 DMR")), ("long_dmr", N_("长周期 DMR 和方向")), ("signal", N_("本轮信号")), ("action", N_("本轮动作")),
    ("stop_price", N_("止损价")), ("stop_order", N_("止损单")), ("stop_cycle", N_("K 线根数")), ("fetch_delay", N_("取数延迟")),
    ("duration", N_("处理耗时")), ("cycle_note", N_("这一行是哪一轮的")),
    ("notional", N_("本币金额")), ("open_hold", N_("暂停")),  # 第二阶段 C-5 第 3 条
)
TASK_CYCLE_COLUMNS = (
    ("cycle_id", N_("轮次")), ("time", N_("时间")), ("short_dmr", N_("短周期 DMR")), ("long_dmr", N_("长周期 DMR 和方向")),
    ("signal", N_("本轮信号")), ("action", N_("本轮动作")), ("fetch_delay", N_("取数延迟")), ("duration", N_("处理耗时")),
)
GATE_EVENT_COLUMNS = (("time", N_("时间")), ("reason", N_("原因")), ("detail", N_("细节")))
# 订单号一列放的是 order_item 的 client_order_id（客户端订单号；order_item 里没有交易所订单号，见 C1 报告 7.2）
ORDER_COLUMNS = (
    ("time", N_("时间")), ("symbol", N_("币种")), ("side", N_("方向")), ("kind", N_("类别")), ("reason", N_("原因")),
    ("qty", N_("数量")), ("price", N_("参考价")), ("result", N_("结果")), ("order_id", N_("客户端订单号")), ("mode", N_("演练 / 真实")),
)
# 第二阶段 C-5 第 4 条：订单页引擎模式另拼的三列（单独的列定义；上面的 ORDER_COLUMNS 不改）。新列标题「下单参考价」，
# 不与现有「参考价」一列重名（§10 R-21 ④）
ORDER_ENGINE_COLUMNS = (("ref_price", N_("下单参考价")), ("avg_price", N_("成交均价")), ("exchange_order_id", N_("交易所订单号")))
ALGO_COLUMNS = (("symbol", N_("币种")), ("side", N_("方向")), ("trigger_price", N_("触发价")), ("qty", N_("数量")),
                ("algo_id", N_("条件单号")), ("updated", N_("更新时间")))
FILL_COLUMNS = (
    ("time", N_("时间")), ("symbol", N_("币种")), ("side", N_("买卖")), ("position_side", N_("持仓方向")), ("qty", N_("数量")),
    ("price", N_("成交价")), ("fee", N_("手续费")), ("realized_pnl", N_("已实现盈亏")), ("order_id", N_("交易所订单号")),
    ("trade_id", N_("成交编号")),
)
NUMERIC_FIELDS = frozenset({"rank", "short_dmr", "long_dmr", "stop_price", "stop_cycle", "fetch_delay", "duration", "qty", "price",
                            "trigger_price", "fee", "realized_pnl", "notional", "ref_price", "avg_price"})
WATCHLIST_AVOID_HEADER = N_("没开仓的原因")
WATCHLIST_ORDER = ("symbol", "side", "first_selected", "score", "held", "avoid")  # 「首次入选时间」提到分数之前
# 第二阶段 C-5 第 2 条：名单页另加的四列，放在「是否已持仓」与「没开仓的原因」之间
WATCHLIST_EXTRA_COLUMNS = (
    {"field": "notional_usdt", "headerName": N_("本币金额"), "width": 132, "type": "rightAligned"},
    {"field": "exchange_leverage", "headerName": N_("交易所杠杆"), "width": 112, "type": "rightAligned"},
    {"field": "margin_mode", "headerName": N_("保证金模式"), "width": 112},
    {"field": "open_hold", "headerName": N_("暂停"), "width": 150, "wrapText": True, "autoHeight": True},
)


def table_columns(spec: Any) -> list[dict[str, Any]]:
    """``(字段, 列头源文)`` 的列表 → Quasar 表格的列定义（列头按当前语言；数值列右对齐）。"""
    out = []
    for field, label in spec if isinstance(spec, (list, tuple)) else ():
        right = field in NUMERIC_FIELDS
        out.append({"name": field, "label": tr(label), "field": field, "align": "right" if right else "left",
                    **({"classes": "dmr-num", "headerClasses": "dmr-num"} if right else {})})
    return out


def keyed(rows: Any) -> list[dict]:
    """表格行加上行键 ``key``（按位置，不依赖任何编号：编号可能是空或重复）。"""
    return [{**row, "key": str(index)} for index, row in enumerate(rows if isinstance(rows, (list, tuple)) else ())
            if isinstance(row, Mapping)]


def engine_position_grid_options(group_key: str, rows: Any) -> dict[str, Any]:
    """持仓页三组（和可能出现的「其他引擎持仓」）的表格选项：列取 ``engine_position_columns``，外观、行样式与
    ``grids.position_grid_options`` 相同（调它用的同一批现成函数，grids 不改）。"""
    prepared = [{**row, "row_class": G.row_class_for(row)} for row in rows if isinstance(row, Mapping)] \
        if isinstance(rows, (list, tuple)) else []
    widths = G.EN_WIDTHS_PENDING if group_key == "untracked" else G.EN_WIDTHS_REGISTERED
    return G._wrapped_headers(G._options(G.locale_widths(engine_position_columns(group_key), widths), prepared))  # noqa: SLF001


def engine_watchlist_grid_options(rows: Any) -> dict[str, Any]:
    """名单页的表格选项：在 ``grids.watchlist_grid_options`` 的结果上把「首次入选时间」提到分数之前，避让原因一列的列头换成
    「没开仓的原因」（内容是 ``watchlist_rows`` 换好的中文）。原有列的宽度与其余选项不变；第二阶段在「没开仓的原因」之前
    加四列（``WATCHLIST_EXTRA_COLUMNS``：本币金额、交易所杠杆、保证金模式、暂停）。"""
    options = G.watchlist_grid_options(list(rows) if isinstance(rows, (list, tuple)) else [])
    columns = [dict(c) for c in options.get("columnDefs", [])]
    by_field = {c.get("field"): c for c in columns}
    if "avoid" in by_field:
        by_field["avoid"]["headerName"] = tr(WATCHLIST_AVOID_HEADER)
    ordered = [by_field[f] for f in WATCHLIST_ORDER if f in by_field]
    extra = [{**column, "headerName": tr(column["headerName"])} for column in WATCHLIST_EXTRA_COLUMNS]  # 第二阶段 C-5 第 2 条
    at = next((index for index, column in enumerate(ordered) if column.get("field") == "avoid"), len(ordered))
    ordered = ordered[:at] + extra + ordered[at:]
    options["columnDefs"] = ordered + [c for c in columns if c.get("field") not in WATCHLIST_ORDER]
    return options


def engine_model_cards(cards: Any) -> list[Any]:
    """策略页三张模型卡：沿用 ``strategyviews.model_cards`` 的结果（状态、绩效不变），一句话说明和介绍换成 bit/ 的模型
    （``ENGINE_MODEL_TAGLINES``、``ENGINE_MODEL_DESCRIPTIONS``）。"""
    out = []
    for card in cards if isinstance(cards, (list, tuple)) else ():
        key = getattr(card, "key", None)
        if key in ENGINE_MODEL_TAGLINES:
            card = replace(card, tagline=tr(ENGINE_MODEL_TAGLINES[key]), description=tr(ENGINE_MODEL_DESCRIPTIONS[key]))
        out.append(card)
    return out


def engine_current_strategy(state: Any, link: LinkStatus, *, now_ms: int, fetched_ms: int | None = None,
                            tz: tzinfo | None = None, env_hint: str | None = None) -> Any:
    """策略页「当前策略」主卡：``strategyviews.current_strategy`` 要缺省模式状态条里的几项（运行方式、抑制原因……），
    引擎模式的状态条没有这几项，所以用缺省模式的生成函数对同一份 ``/state`` 算一次；介绍换成 bit/ 的模型。"""
    bar = S.build_status_bar(state if isinstance(state, Mapping) else None, link, now_ms=now_ms, fetched_ms=fetched_ms, tz=tz,
                             env_hint=env_hint)
    view = SV.current_strategy(state if isinstance(state, Mapping) else None, bar)
    key = view.key
    if isinstance(key, str) and key in ENGINE_MODEL_TAGLINES:
        view = replace(view, tagline=tr(ENGINE_MODEL_TAGLINES[key]), description=tr(ENGINE_MODEL_DESCRIPTIONS[key]))
    return view


def fills_note(state: Any) -> str:
    """订单成交页的成交页签：引擎是演练模式时写一句「演练模式不查成交……」；真实模式或模式未知时是空串。"""
    return tr(FILLS_DRY_NOTE) if engine_of(state).get("mode") == "dry" else ""


ROLE_LABELS = {ROLE_DEVELOPER: N_("项目总开发师"), ROLE_INVESTOR: N_("投资人")}
SETTING_EFFECTIVE = N_("已写给引擎的值：{value}")  # 第二阶段 C-2 第 2 条（WP-19 第 4 条）
SETTING_DIFFERS = N_("（和现值不同，引擎还没用上）")
SETTING_EDITORS = N_("谁能改：{roles}")
REAUTH_TITLE = N_("确认真实模式：请再输入一次口令")
REAUTH_HINT = N_("把「真实模式确认」改成是之前，内核要求刚输过口令；口令只用于这一次校验。")
CLEAR_TEXT = N_("清空")


def setting_texts(row: Any) -> tuple[str, str]:
    """设置页每项多出的两行（§6.4 /settings）：已写给引擎的值（第二阶段 C-2 第 2 条；和现值不同时注明），谁能改（角色的中文名，按 ``editable_by``）。"""
    effective = getattr(row, "effective_text", "") or DASH
    line = tr(SETTING_EFFECTIVE).format(value=effective)
    if getattr(row, "differs", False):
        line += tr(SETTING_DIFFERS)
    roles = getattr(row, "editable_by", ()) or ()
    names = tr("、").join(tr(ROLE_LABELS[r]) if r in ROLE_LABELS else str(r) for r in roles) or DASH
    return line, tr(SETTING_EDITORS).format(roles=names)


def engine_trade_grid_options(rows: Any) -> dict[str, Any]:
    """逐笔页的表格选项：``grids.trade_grid_options`` 原样（列不变，P4-D31）；带「（估）」的行，净盈亏的正负着色按去掉
    「（估）」之后的数判断（否则带标记的文字认不出正负，会变成中性色）。"""
    rows = [row for row in rows if isinstance(row, Mapping)] if isinstance(rows, (list, tuple)) else []
    options = G.trade_grid_options(rows)
    mark = tr(ESTIMATE_MARK)
    for prepared, row in zip(options.get("rowData", []), rows):
        net = row.get("net")
        if row.get("estimated") is True and isinstance(net, str) and net.endswith(mark):
            prepared[G.NET_SIGN_FIELD] = A.shown_sign(net[: -len(mark)])
    return options


def role_blocked(row: Any, role: str) -> bool:
    """设置页：当前账号的生效角色不在这一项的 ``editable_by`` 里（输入框和保存按钮禁用，旁边写「只有项目总开发师能改」）。"""
    editable_by = getattr(row, "editable_by", None)
    return bool(getattr(row, "engine_used", False)) and isinstance(editable_by, tuple) and role not in editable_by


__all__ = [
    "ACTION_LABELS", "AVOID_LABELS", "Card", "ENGINE_CHIP_GROUP_OF", "ENGINE_CHIP_LABELS", "ENGINE_CORRECTION_THRESHOLDS",
    "ENGINE_DMR_PERIODS", "ENGINE_MODEL_DESCRIPTIONS", "ENGINE_MODEL_TAGLINES", "ENGINE_OPS_TIMEOUT_S", "ENGINE_PERIOD_MS",
    "ENGINE_PRIMARY_CHIPS", "ENGINE_STATUS_BAR_FIELDS", "ENGINE_SWITCH_TARGETS", "EnginePositionGroup", "OpEnding", "RiskBlock",
    "SIGNAL_LABELS", "SOURCE_LABELS", "TREND_LABELS", "algo_rows", "avoid_text", "build_engine_status_bar", "close_all_ending",
    "close_all_rows", "close_result", "default_kline_tf", "effective_role", "engine_banners", "engine_config_groups",
    "engine_link_notice", "engine_position_columns", "engine_position_groups", "engine_position_kpis", "engine_strategy_params",
    "fill_rows", "is_engine", "kline_timeframes", "order_rows", "overview_cards", "period_ms", "risk_blocks", "same_value",
    "switch_unknown", "task_detail", "task_rows", "task_summary", "trade_rows", "watchlist_rows",
]


# ------------------------------------------------------------------ 应急平仓通道（P4 补充约定 X1 §5，层 X1c）
# 只读 ``/state.engine.rescue``（X1 §3.10）、``/state.engine.link``、``/state.me.role`` 和持仓行数。``/state.engine`` 里没有 ``rescue``
# 键（内核没开通道开关）时一律是「未启用」：横幅、状态条、正文顶行、弹窗的文字全部照 P4 原样，一个字不加（X1 §5.1，评审 M2）。
# 内核给的 ``message``（R1–R6、通道状态说明）原样显示，不翻译。

RESCUE_POLL_LIMIT_S = 300.0  # 乙、丙状态下平仓弹窗轮询的最长时间（X1 §11 V4；§5.2 原写 240，以 V4 为准）
RESCUE_ENGINE_SETTLE_S = 45  # 内核先等「启动中 / 刚死」的引擎最多这么久（X1 §3.2 RESCUE_ENGINE_SETTLE_S）
RESCUE_START_TIMEOUT_S = 90  # 内核从启动通道到通道就绪最多等这么久（X1 §3.2 RESCUE_START_TIMEOUT_S）
RESCUE_CLOSE_ALL_MIN_WAIT_S = 60  # 一键全平等回执的下限（X1 §3.5：max(60, close_all_timeout_s)）
RESCUE_POLL_MARGIN_S = 15  # 一键全平弹窗轮询上限里多留的余量（X1 §11 V4）
RESCUE_CLOSE_ALL_TIMEOUT_KEY = "close_all_timeout_s"  # /config 里一键全平整体时限的键

# RescueView.phase：五种状态（X1 §5.1 的甲、甲′、乙、丙、丁）加「未启用」
RV_OFF = "off"  # 未启用：照 P4
RV_ENGINE = "engine"  # 甲 引擎在运行
RV_ENGINE_STUCK = "engine_stuck"  # 甲′ 引擎进程在、没有响应
RV_AVAILABLE = "available"  # 乙 引擎没在运行，平仓时会走通道
RV_ACTIVE = "active"  # 丙 通道启动中 / 运行中
RV_IMPOSSIBLE = "impossible"  # 丁 平不了
RESCUE_PHASES = frozenset({"engine", "engine_starting", "available", "manual", "starting", "active", "stuck", "unavailable"})
RESCUE_STAGES = frozenset({"wait_engine", "start_channel"})
RESCUE_BANNER_KEYS = ("engine_stuck", "rescue_available", "rescue_active", "rescue_impossible")

# 横幅（X1 §5.1 第二行）
ENGINE_STUCK_BANNER = N_("引擎进程在，但没有响应：网页上的平仓可能不会被执行。请联系项目总开发师；需要马上平仓请在 Binance 页面上操作")
RESCUE_AVAILABLE_BANNER = N_("引擎没在运行。平掉此仓、部分平仓、一键全平仍然可用：会启动应急平仓通道来执行，它只能平仓、不会开仓")
RESCUE_ENGINE_STARTING_BANNER = N_("引擎正在启动，还没有开始执行指令。平掉此仓、部分平仓、一键全平仍然可用：会启动应急平仓通道来执行，"
                                   "它只能平仓、不会开仓（会先等引擎最多 45 秒）")
RESCUE_ACTIVE_BANNER = N_("应急平仓通道运行中（{mode}，已处理 {n} 条指令）：只能平仓。它退出之前引擎不能启动")
RESCUE_STARTING_BANNER = N_("应急平仓通道启动中（{mode}，已处理 {n} 条指令）：只能平仓。它退出之前引擎不能启动")
RESCUE_MODE_UNKNOWN = N_("模式未知")
RESCUE_MANUAL_BANNER = N_("引擎没在运行，应急平仓通道需要项目总开发师在主机上手动启动；在那之前网页上平不了仓")
RESCUE_UNAVAILABLE_BANNER = N_("引擎没在运行，应急平仓通道用不了（{message}）：需要平仓请联系项目总开发师，或在 Binance 页面上操作")
RESCUE_STUCK_BANNER = N_("应急平仓通道在运行但没有响应：请联系项目总开发师，或在 Binance 页面上操作")
RESCUE_INVESTOR_EXTRA = N_("平仓之后引擎需要项目总开发师重新启动")  # 乙、丙、丁的横幅末尾，投资人多出的一句（X1 §5.3）
RESCUE_SENTENCES = N_("{text}。{extra}")

# 状态条「引擎心跳」一格（X1 §5.1 第三行）
ENGINE_STUCK_DETAIL = N_("进程在，没有响应")
RESCUE_LINK_DEAD = N_("引擎没在运行")
RESCUE_LINK_ENGINE_STARTING = N_("引擎启动中")
RESCUE_LINK_AVAILABLE_DETAIL = N_("可平仓：会启动应急平仓通道")
RESCUE_LINK_ACTIVE = N_("应急平仓通道运行中")
RESCUE_LINK_STARTING = N_("应急平仓通道启动中")
RESCUE_LINK_ACTIVE_DETAIL = N_("{mode} · 进程 {pid} · 已处理 {n} 条 · 预计 {time} 退出")
RESCUE_DETAIL_JOIN = N_("{a}；{b}")

# 各页正文顶上那一行（X1 §5.1 第四行）
RESCUE_AVAILABLE_NOTICE = N_("引擎没在运行，以下是最后一次记录；平仓仍可用（应急平仓通道）")
RESCUE_ACTIVE_NOTICE = N_("应急平仓通道运行中：持仓以下表为准，价格和浮动盈亏是引擎最后一次记录")
RESCUE_IMPOSSIBLE_NOTICE = N_("引擎没在运行，以下是最后一次记录")

# 三个平仓弹窗（X1 §5.2）
RESCUE_DIALOG_HEAD = N_("引擎没在运行：这次平仓由应急平仓通道执行。")
RESCUE_DIALOG_HEAD_ENGINE_STARTING = N_("引擎正在启动：会先等它最多 45 秒，等不到就由应急平仓通道执行。")
RESCUE_DIALOG_START_TIME = N_("启动它可能要 10 到 90 秒；")
RESCUE_DIALOG_TAIL = N_("开仓闸会被关上。下面的数量和价格是引擎最后一次记录的，实际以回执为准")
RESCUE_DIALOG_DRY = N_("演练模式：不发真实订单")
RESCUE_WAIT_ENGINE_TEXT = N_("引擎刚停止或正在启动：正在等它恢复（最多 45 秒）……")
RESCUE_START_CHANNEL_TEXT = N_("正在启动应急平仓通道……")
RESCUE_HANDED_TEXT = N_("指令已交给应急平仓通道，进行中……")
RESCUE_RESULT_PREFIX = N_("（应急平仓通道）")
RESCUE_RESULT_TEXT = N_("{prefix}{text}")
RESCUE_AFTER_CLOSE = N_("引擎仍未运行：还有 {n} 笔持仓在引擎重新启动之前没有引擎管理（已挂在交易所上的止损单仍有效）。"
                        "请联系项目总开发师启动引擎，或用一键全平全部平掉")
RESCUE_STOP_ADVICE = N_("引擎不在，没有程序会补挂止损。建议马上对这笔仓再按一次『平掉此仓』")
RESCUE_CLOSE_ALL_WARNED = N_("已执行，但带有警告，请到持仓页和 Binance 页面核对")
RESCUE_CLOSE_ALL_STILL_RUNNING = N_("仍在进行，请到操作日志查看结果")
# 持仓列表还没加载（None）时代替「还有 N 笔」（X1 §11 V7 (6)；文字照 V9 X1c-3 (3)）
RESCUE_AFTER_CLOSE_UNLOADED = N_("请到持仓页核对剩下的仓；引擎重新启动之前，这些仓没有引擎管理")
STOP_NOT_REPLACED_TEXT = N_("{symbol} 剩余的仓可能没有交易所止损单（旧单号 {old_id}）")
STOP_CANCEL_PENDING_TEXT = N_("{symbol} 的旧止损单没撤掉，单号 {ids}")
# 回执警告的原文（REPO/bit/multi/commands.py 的 _patch_remaining、_cleanup）：
#   "<币种>: stop_order_not_replaced old_id=<单号> (old order may still be live ...)"、"<币种>: stop_cancel_pending <单号,单号>"
_STOP_NOT_REPLACED = re.compile(r"^\s*(?P<symbol>[^:]*?)\s*:\s*stop_order_not_replaced\b(?:\s+old_id=(?P<old_id>[^\s,(]+))?")
_STOP_CANCEL_PENDING = re.compile(r"^\s*(?P<symbol>[^:]*?)\s*:\s*stop_cancel_pending\b(?:\s+(?P<ids>\S+))?")
STOP_WARNING_CODES = ("stop_order_not_replaced", "stop_cancel_pending")
STOP_NOT_REPLACED_CODE = "stop_order_not_replaced"  # 「再按一次」看的是这一种（X1 §11 V9 X1c-3 (4)：不靠元组里的位置取）


@dataclass(frozen=True)
class RescueView:
    """应急平仓通道在页面上的样子（X1 §5.1）。``phase`` 是五种状态之一或 ``RV_OFF``（未启用：所有字段都是空，页面照 P4）。

    - ``banner``：通栏横幅（键 ``engine_stuck`` / ``rescue_*``）；没有是 None。甲′ 的横幅详情由 ``engine_banners`` 接过 P4 失联横幅的详情。
    - ``link_text`` / ``link_tone`` / ``link_detail``：状态条「引擎心跳」一格；``link_text`` 是 None 时文字和色调照 P4
      （甲′ 只在详情里加「进程在，没有响应」）。
    - ``notice``：各页正文顶上那一行；None 时照 P4。
    - ``dialog_note``：三个平仓弹窗顶部的提示（警示色）；None 时不显示。
    - ``progress_text``：确认之后「进行中」时的文字（随 ``rescue.stage``）；None 时照 P4。X1 §11 V16 (1)：甲、甲′、丁有 ``stage``
      时也按 ``stage`` 给，没有 ``stage`` 时是 None。
    - ``poll_limit_s``：平掉此仓、部分平仓弹窗轮询的最长秒数（乙、丙 300，其余照 P4 的 90）。
    - ``result_prefix``：``result.rescue`` 存在时终态文字前面加的那几个字；``after_close_note``：平完之后的提醒（模板，带 ``{n}``）。
    """

    phase: str = RV_OFF
    banner: S.Banner | None = None
    link_text: str | None = None
    notice: str | None = None
    dialog_note: str | None = None
    progress_text: str | None = None
    poll_limit_s: float = ENGINE_POLL_LIMIT_S
    result_prefix: str = ""
    after_close_note: str = ""
    link_tone: str = ""
    link_detail: str = ""
    rescue_phase: str | None = None  # /state.engine.rescue.phase 原值
    stage: str | None = None  # /state.engine.rescue.stage：wait_engine / start_channel / None
    mode: str | None = None  # 通道的模式：dry / live / None

    @property
    def enabled(self) -> bool:
        """内核开了通道开关（``/state.engine`` 里有 ``rescue`` 键，``phase`` 认得）。"""
        return self.phase != RV_OFF

    @property
    def via_rescue(self) -> bool:
        """乙、丙：这时按平仓会由应急平仓通道执行（弹窗顶部提示、轮询 300 秒只在这两种状态；「进行中」文字按 stage，见 ``progress_text``）。"""
        return self.phase in (RV_AVAILABLE, RV_ACTIVE)


def rescue_of(state: Any) -> Mapping[str, Any] | None:
    """``/state.engine.rescue``；没有这个键（开关没开）或不是对象时是 None。"""
    rescue = engine_of(state).get("rescue")
    return rescue if isinstance(rescue, Mapping) else None


def _rescue_mode_label(mode: Any) -> str:
    return tr(ENGINE_MODE_LABELS[mode]) if mode in ENGINE_MODE_LABELS else tr(RESCUE_MODE_UNKNOWN)


def _count(value: Any) -> str:
    number = _int(value)
    return DASH if number is None else str(number)


def _with_investor(text: str, investor: bool) -> str:
    return tr(RESCUE_SENTENCES).format(text=text, extra=tr(RESCUE_INVESTOR_EXTRA)) if investor else text


def _rescue_stage_text(stage: str | None) -> str | None:
    """按 ``rescue.stage`` 的「进行中」文字：``wait_engine`` → 「正在等它恢复」，``start_channel`` → 「正在启动应急平仓通道」，
    没有 ``stage`` → None。X1 §11 V16 (1)：不论哪种状态都先看它（甲、甲′、丁没有 ``stage`` 时照 P4）。"""
    if stage == "wait_engine":
        return tr(RESCUE_WAIT_ENGINE_TEXT)
    if stage == "start_channel":
        return tr(RESCUE_START_CHANNEL_TEXT)
    return None


def _rescue_progress(phase: str, stage: str | None) -> str:
    """乙、丙状态下「进行中」的文字（X1 §5.2）：按 ``rescue.stage``；没有 ``stage`` 时，通道已在运行 → 「指令已交给应急平仓通道」，
    通道启动中 → 「正在启动应急平仓通道」，引擎正在启动 → 「正在等它恢复」，引擎早就不在 → 「正在启动应急平仓通道」。"""
    by_stage = _rescue_stage_text(stage)
    if by_stage is not None:
        return by_stage
    if phase == "active":
        return tr(RESCUE_HANDED_TEXT)
    if phase == "engine_starting":
        return tr(RESCUE_WAIT_ENGINE_TEXT)
    return tr(RESCUE_START_CHANNEL_TEXT)


def rescue_view(state: Any, *, tz: tzinfo | None = None) -> RescueView:
    """五种状态（X1 §5.1）。纯逻辑，坏数据不抛异常：``rescue`` 不是对象、``phase`` 不认得 → 未启用（照 P4）。"""
    rescue = rescue_of(state)
    if rescue is None:
        return RescueView()
    phase = rescue.get("phase")
    if phase not in RESCUE_PHASES:
        return RescueView()
    stage = rescue.get("stage") if rescue.get("stage") in RESCUE_STAGES else None
    mode = rescue.get("mode") if rescue.get("mode") in ENGINE_MODE_LABELS else None
    investor = _map(_map(state).get("me")).get("role") == ROLE_INVESTOR
    common: dict[str, Any] = {"rescue_phase": phase, "stage": stage, "mode": mode, "result_prefix": tr(RESCUE_RESULT_PREFIX),
                              "after_close_note": tr(RESCUE_AFTER_CLOSE)}
    if phase == "engine":
        if link_of(state) == "lost":  # 甲′：心跳超过 60 秒没更新，锁还被引擎占着，通道起不来
            return RescueView(RV_ENGINE_STUCK, banner=S.Banner("engine_stuck", tr(ENGINE_STUCK_BANNER), "danger"),
                              link_detail=tr(ENGINE_STUCK_DETAIL), progress_text=_rescue_stage_text(stage), **common)
        return RescueView(RV_ENGINE, progress_text=_rescue_stage_text(stage), **common)  # 甲：照 P4（有 stage 时按 stage，V16 (1)）
    if phase in ("available", "engine_starting"):  # 乙
        starting = phase == "engine_starting"
        banner = tr(RESCUE_ENGINE_STARTING_BANNER if starting else RESCUE_AVAILABLE_BANNER)
        head = tr(RESCUE_DIALOG_HEAD_ENGINE_STARTING if starting else RESCUE_DIALOG_HEAD)
        note = head + tr(RESCUE_DIALOG_START_TIME) + tr(RESCUE_DIALOG_TAIL)
        return RescueView(
            RV_AVAILABLE, banner=S.Banner("rescue_available", _with_investor(banner, investor), "danger"),
            link_text=tr(RESCUE_LINK_ENGINE_STARTING if starting else RESCUE_LINK_DEAD), link_tone="danger",
            link_detail=tr(RESCUE_LINK_AVAILABLE_DETAIL), notice=tr(RESCUE_AVAILABLE_NOTICE),
            dialog_note=note + ("\n" + tr(RESCUE_DIALOG_DRY) if mode == "dry" else ""),
            progress_text=_rescue_progress(phase, stage), poll_limit_s=RESCUE_POLL_LIMIT_S, **common)
    if phase in ("starting", "active"):  # 丙
        running = phase == "active"
        banner = tr(RESCUE_ACTIVE_BANNER if running else RESCUE_STARTING_BANNER).format(
            mode=_rescue_mode_label(mode), n=_count(rescue.get("commands_done")))
        detail = tr(RESCUE_LINK_ACTIVE_DETAIL).format(mode=_rescue_mode_label(mode), pid=_count(rescue.get("pid")),
                                                      n=_count(rescue.get("commands_done")),
                                                      time=fmt_clock(_int(rescue.get("idle_deadline_ms")), tz))
        note = tr(RESCUE_DIALOG_HEAD) + tr(RESCUE_DIALOG_TAIL)
        return RescueView(
            RV_ACTIVE, banner=S.Banner("rescue_active", _with_investor(banner, investor), "warn"),
            link_text=tr(RESCUE_LINK_ACTIVE if running else RESCUE_LINK_STARTING), link_tone="warn", link_detail=detail,
            notice=tr(RESCUE_ACTIVE_NOTICE), dialog_note=note + ("\n" + tr(RESCUE_DIALOG_DRY) if mode == "dry" else ""),
            progress_text=_rescue_progress(phase, stage), poll_limit_s=RESCUE_POLL_LIMIT_S, **common)
    # 丁：manual / unavailable / stuck
    if phase == "manual":
        text = tr(RESCUE_MANUAL_BANNER)
    elif phase == "unavailable":
        text = tr(RESCUE_UNAVAILABLE_BANNER).format(message=_str(rescue.get("message")) or DASH)
    else:
        text = tr(RESCUE_STUCK_BANNER)
    return RescueView(
        RV_IMPOSSIBLE, banner=S.Banner("rescue_impossible", _with_investor(text, investor), "danger"),
        link_text=tr(RESCUE_LINK_DEAD), link_tone="danger", link_detail=text, notice=tr(RESCUE_IMPOSSIBLE_NOTICE),
        dialog_note=text, progress_text=_rescue_stage_text(stage), **common)  # 丁：有 stage 时按 stage，没有照 P4（V16 (1)）


def _rescue_banners(state: Any, banners: list[S.Banner]) -> list[S.Banner]:
    """``engine_banners`` 的应急分支：甲′ 用 ``engine_stuck`` 换掉 ``engine_lost``（详情照旧是最后心跳）；乙、丙、丁的 ``rescue_*``
    横幅也换掉 ``engine_lost``（同一件事只说一遍），``engine_missing`` 照出。横幅排在环境类横幅之后。未启用、甲：原样返回。"""
    view = rescue_view(state)
    if view.banner is None:
        return banners
    lost = next((b for b in banners if b.key == "engine_lost"), None)
    banner = view.banner
    if view.phase == RV_ENGINE_STUCK and lost is not None:
        banner = replace(banner, detail=lost.detail)
    kept = [b for b in banners if b.key != "engine_lost"]
    at = sum(1 for b in kept if b.key in ENGINE_ENV_BANNER_KEYS)
    return [*kept[:at], banner, *kept[at:]]


def _rescue_link_chip(state: Any, chip: S.Chip, *, tz: tzinfo | None = None) -> S.Chip:
    """状态条「引擎心跳」一格的应急分支（X1 §5.1 第三行）。未启用、甲：原样。"""
    view = rescue_view(state, tz=tz)
    if view.phase == RV_ENGINE_STUCK:
        detail = tr(RESCUE_DETAIL_JOIN).format(a=chip.detail, b=view.link_detail) if chip.detail else view.link_detail
        return replace(chip, detail=detail)
    if view.link_text is None:
        return chip
    return replace(chip, text=view.link_text, tone=view.link_tone, detail=view.link_detail)


def rescue_close_all_poll_limit_s(config_items: Any) -> float:
    """乙、丙状态下一键全平弹窗轮询的最长秒数（X1 §11 V4）：``max(300, 45 + 90 + max(60, close_all_timeout_s) + 15)``，
    ``close_all_timeout_s`` 取 ``GET /config`` 的值；取不到按 60 算（结果仍是 300）。"""
    timeout = None
    for item in _dicts(config_items):
        if item.get("key") == RESCUE_CLOSE_ALL_TIMEOUT_KEY:
            timeout = _dec(item.get("value"))
    wait = max(Decimal(RESCUE_CLOSE_ALL_MIN_WAIT_S), timeout if timeout is not None else Decimal(0))
    total = RESCUE_ENGINE_SETTLE_S + RESCUE_START_TIMEOUT_S + wait + RESCUE_POLL_MARGIN_S
    return float(max(Decimal(str(RESCUE_POLL_LIMIT_S)), total))


def is_stop_warning(warning: str) -> bool:
    """回执警告是不是「止损单没换上」「旧止损单没撤掉」两种之一（X1 §5.2，评审 B5）。"""
    return any(code in warning for code in STOP_WARNING_CODES)


def stop_warning_text(warning: str) -> str:
    """两种止损单警告换成中文（引擎在不在都用；只在开了通道开关时用，未启用时照 P4 原文）；其余原样。"""
    found = _STOP_NOT_REPLACED.match(warning)
    if found and found.group("symbol"):
        return tr(STOP_NOT_REPLACED_TEXT).format(symbol=found.group("symbol"), old_id=found.group("old_id") or DASH)
    found = _STOP_CANCEL_PENDING.match(warning)
    if found and found.group("symbol"):
        return tr(STOP_CANCEL_PENDING_TEXT).format(symbol=found.group("symbol"), ids=found.group("ids") or DASH)
    return warning


def result_rescue(result: Any) -> Mapping[str, Any] | None:
    """操作结果里的 ``rescue``（只有走通道时才有，X1 §3.3）；没有是 None。"""
    rescue = _map(result).get("rescue")
    return rescue if isinstance(rescue, Mapping) else None


RESCUE_NO_PREFIX_PROBLEM = "command_expired"  # X1 §11 V12 (2)（修补轮 FR-C）


def _rescue_prefix(rescue: Mapping | None) -> str:
    """终态文字前面加的「（应急平仓通道）」：``result.rescue`` 存在时加；``rescue.problem == "command_expired"``（执行方在等回执
    期间没了、指令已经过期，§11 V11 (1)）不加（X1 §11 V12 (2)：引擎那条路回退时通道一次都没有启动过）。没有 ``rescue``：空串。"""
    if rescue is None or rescue.get("problem") == RESCUE_NO_PREFIX_PROBLEM:
        return ""
    return tr(RESCUE_RESULT_PREFIX)


def rescue_held_count(positions: Any, *, closed_id: Any = None) -> int:
    """平完之后还剩几笔引擎持仓（``/positions`` 里状态不是 closed 的行；``closed_id`` 是刚被整笔平掉的那一笔，不算）。"""
    count = 0
    for item in _dicts(positions):
        if item.get("status") == "closed":
            continue
        if closed_id is not None and item.get("id") == closed_id:
            continue
        count += 1
    return count


@dataclass(frozen=True)
class RescueEnding:
    """平掉此仓、部分平仓的终态（X1 §5.2）：``ending`` 是结果行；``stop_advice``（危险色）、``after_close``（警示色）、
    ``dry_note`` 是结果行下面另加的几段，空串就不显示。"""

    ending: OpEnding
    stop_advice: str = ""
    after_close: str = ""
    dry_note: str = ""


def rescue_close_result(op: str, status: str, result: Any, state: Any, *, positions: Any = None,
                        position_id: Any = None) -> RescueEnding:
    """「部分平仓」「平掉此仓」的结果文字，带应急分支（X1 §5.2）。开关没开（``state`` 里没有 ``rescue``）而结果里也没有
    ``rescue`` 时，和 ``close_result`` 逐字相同（P4 原样）。

    开了开关：两种止损单警告换成中文（引擎在时只有这一样不同）；``result.rescue`` 存在时，终态文字前加「（应急平仓通道）」
    （``problem == "command_expired"`` 时不加（X1 §11 V12 (2)），结果那一行和 P4 的「结果未知」逐字相同），
    失败、拒绝仍是内核 ``message`` 原文（R1–R6）；成功并带止损单警告 → 结果行危险色、加「再按一次平掉此仓」（只在止损单没换上、
    或没有整笔平掉时，X1 §11 V7 (2)）；成功而持仓表里还有 N ≥ 1 笔 → 「引擎仍未运行：还有 N 笔持仓……」，持仓表还没加载
    （``positions`` 是 None）→ 「请到持仓页核对剩下的仓；引擎重新启动之前，这些仓没有引擎管理」（V7 (6)、V9）；
    回执的 ``mode`` 是 dry → 「演练模式：不发真实订单」。"""
    base = close_result(op, status, result)
    rescue = result_rescue(result)
    if not base.done or (rescue is None and not rescue_view(state).enabled):
        return RescueEnding(base)
    raw_warnings = result_warnings(result)
    warnings = tuple(stop_warning_text(w) for w in raw_warnings)
    if rescue is None:
        return RescueEnding(replace(base, warnings=warnings))
    text = tr(RESCUE_RESULT_TEXT).format(prefix=_rescue_prefix(rescue), text=base.text)  # V12 (2)：command_expired 不加前缀
    tone, advice, after = base.tone, "", ""
    if status == "succeeded":
        closed = _map(result).get("position_closed") is True
        # X1 §11 V7 (2)：「再按一次平掉此仓」只在止损单没换上、或这笔仓没有整笔平掉时给；整笔平掉而只有旧止损单没撤掉 → 只显示警告
        if any(is_stop_warning(w) for w in raw_warnings) and (
                not closed or any(STOP_NOT_REPLACED_CODE in w for w in raw_warnings)):
            tone, advice = "danger", tr(RESCUE_STOP_ADVICE)
        if positions is None:  # X1 §11 V7 (6)：持仓列表还没加载，数不出还剩几笔
            after = tr(RESCUE_AFTER_CLOSE_UNLOADED)
        else:
            held = rescue_held_count(positions, closed_id=position_id if closed else None)
            if held >= 1:
                after = tr(RESCUE_AFTER_CLOSE).format(n=held)
    dry = tr(RESCUE_DIALOG_DRY) if rescue.get("mode") == "dry" else ""
    return RescueEnding(OpEnding(text, tone, warnings), advice, after, dry)


def rescue_close_all_ending(status: str, result: Any, state: Any) -> OpEnding | None:
    """一键全平弹窗的收尾，带应急分支（X1 §5.2）。开关没开而结果里也没有 ``rescue``：和 ``close_all_ending`` 相同（P4 原样）。
    开了开关：警告的两种止损单译文也用上；``result.rescue`` 存在时文字前加「（应急平仓通道）」
    （``problem == "command_expired"`` 时不加（X1 §11 V12 (2)））；失败、拒绝、部分完成、结果未知时
    显示内核 ``message`` 原文（R1–R6 都带 ``result.rescue``，就是这样到页面上的）。"""
    rescue = result_rescue(result)
    if rescue is None and not rescue_view(state).enabled:
        return close_all_ending(status, result)
    data = _map(result)

    def prefixed(text: str) -> str:
        return tr(RESCUE_RESULT_TEXT).format(prefix=_rescue_prefix(rescue), text=text) if rescue is not None else text

    if status == "succeeded":
        warnings = result_warnings(result)
        if not warnings:
            return None
        texts = tuple(stop_warning_text(warning_text(w)) for w in warnings)
        return OpEnding(prefixed(tr(RESCUE_CLOSE_ALL_WARNED) if rescue is not None else tr(CLOSE_ALL_WARNED)), "warn", texts)
    message = _str(data.get("message")) or _str(data.get("reason"))
    if rescue is None:  # 引擎执行的（甲）：只多两种止损单译文，别的照 P4
        return None
    if status in ("partial", "failed", "rejected") and message:
        return OpEnding(prefixed(message), "danger")
    if status in ("unknown", "aborted") and message:
        return OpEnding(prefixed(tr("{text}（{tail}）").format(text=tr(OP_UNKNOWN_TEXT), tail=message)), "unknown")
    return None


def rescue_still_running(via_rescue: bool) -> OpEnding:
    """平掉此仓、部分平仓轮询满时限仍在进行（X1 §11 V7 (1)）：走通道（乙、丙）时和一键全平一样写「仍在进行，请到操作日志查看
    结果」；其余照 P4 的 ``close_still_running``（「还在等引擎处理……」）。"""
    if via_rescue:
        return OpEnding(tr(RESCUE_CLOSE_ALL_STILL_RUNNING), "unknown")
    return close_still_running()


def rescue_finish_text(text: str, result: Any) -> str:
    """一键全平收尾那一行（进度行）：``result.rescue`` 存在时前面加「（应急平仓通道）」，否则原样；
    ``problem == "command_expired"`` 时不加（X1 §11 V12 (2)），也是原样。"""
    if result_rescue(result) is None:
        return text
    return tr(RESCUE_RESULT_TEXT).format(prefix=_rescue_prefix(result_rescue(result)), text=text)  # V12 (2)


__all__ += [
    "RESCUE_POLL_LIMIT_S", "RescueEnding", "RescueView", "is_stop_warning", "rescue_close_all_ending",
    "rescue_close_all_poll_limit_s", "rescue_close_result", "rescue_finish_text", "rescue_held_count", "rescue_of",
    "rescue_view", "result_rescue", "stop_warning_text",
]
__all__ += ["rescue_still_running"]  # X1 §11 V7 (1)（层 X1c-2）


# ------------------------------------------------------------------ 第二阶段（stage 2，约定 §3.C；字段名以 §2.6 与 K 层实现为准）
# 只读 /state.engine 的第二阶段新键（capabilities、ledger_ext_error、open_holds、stop_missing、exchange_orders、account_config、
# anomalies、exposure）与各列表接口的新字段。控制台不自己做交易判断；取不到的数一律显示「—」或写明原因，不显示 0。

NOT_SUPPORTED = N_("引擎版本还不支持（需要第二阶段的引擎）")
NOT_CHECKED_YET = N_("还没核对（引擎启动后第一轮结束才有）")
DRY_NOT_CHECKED = N_("演练不查")
NONE_TEXT = N_("无")
PER_SYMBOL_CAPABILITY = "per_symbol_notional"
SYMBOL_AMOUNTS_KEY = "trade_notional_by_symbol"
SYMBOL_AMOUNTS_UNSUPPORTED = N_("单币种金额要第二阶段的引擎才生效，现在按全局金额")
SYMBOL_AMOUNTS_HINT = N_("每行一个：合约代码=金额，例如 LTCUSDT=20；留空 = 所有币用全局单笔金额")
PER_SYMBOL_NOT_EFFECTIVE = N_("未生效，按全局")
# 暂停表的原因（引擎写进 open_holds 的 reason；§2.4「暂停表」一列为「是」的四种）。不认识的原样显示
HOLD_REASON_LABELS = {
    "open_outcome_unknown": N_("开仓结果不明"),
    "fill_mismatch": N_("成交数量不符"),
    "foreign_order": N_("有不是引擎的挂单"),
    "qty_mismatch": N_("数量与交易所不一致"),
}


def _whole(value: Any) -> int | None:
    """整数（含没有小数部分的 Decimal、浮点）；不是数、不是整数给 None。"""
    if _int(value) is not None:
        return value
    number = _dec(value)
    if number is None or number != number.to_integral_value():
        return None
    return int(number)


def _plain(value: Any) -> str:
    """数按原值显示（去掉多余的 0，不用指数形式）；不是数显示「—」。"""
    number = _dec(value)
    if number is None:
        return DASH
    text = format(number.normalize(), "f")
    return "0" if text in ("-0", "") else text


def _usdt(value: Any) -> str:
    return f"{fmt_money(value)} USDT" if _dec(value) is not None else DASH


def capabilities_of(state: Any) -> list[str] | None:
    """``/state.engine.capabilities``：内核采信了引擎的能力标记时是字符串列表，否则（旧引擎、上一进程留下的）None。"""
    value = engine_of(state).get("capabilities")
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else None


def per_symbol_effective(state: Any) -> bool:
    """单币种金额在引擎里生效：能力标记里有 ``per_symbol_notional``（与内核 ``/watchlist.per_symbol_effective`` 同一判法）。"""
    return PER_SYMBOL_CAPABILITY in (capabilities_of(state) or [])


def symbol_amounts_of(state: Any) -> Mapping[str, Any]:
    """引擎拿到的单币种金额表（``/state.engine.bridge.effective.trade_notional_by_symbol``，``{名单写法: 金额}``）；没有是空表。"""
    table = effective_of(state).get(SYMBOL_AMOUNTS_KEY)
    return table if isinstance(table, Mapping) else {}


def notional_text(symbol: Any, notional: Any, per_symbol: bool, table: Mapping[str, Any]) -> str:
    """名单页、任务页的「本币金额」一格：内核给的本币生效金额；单币种金额在引擎里不生效而这个币在单币种表里时，写「未生效，按全局」，
    不显示表里的值（K-S-9）。内核没给（旧内核、设置还没写成过）显示「—」。"""
    if not per_symbol and isinstance(symbol, str) and symbol in table:
        return tr(PER_SYMBOL_NOT_EFFECTIVE)
    return fmt_number(notional) if _dec(notional) is not None else DASH


def hold_reason_text(code: Any) -> str:
    """暂停原因代码 → 中文；不认识的原样；空 → 空串。"""
    return _code(HOLD_REASON_LABELS, code) if isinstance(code, str) else ""


def symbol_amounts_unsupported(state: Any, value: Any) -> bool:
    """设置页「单币种单笔金额」一行要不要写警示：表不空，而引擎的能力标记里没有 ``per_symbol_notional``（含 null）。"""
    return isinstance(value, Mapping) and bool(value) and not per_symbol_effective(state)


def settings_version_text(state: Any) -> str:
    """设置页引擎分区顶部的一行：已写的设置版本、引擎已读的设置版本；取不到写「—」。"""
    engine = engine_of(state)
    written = _int(_map(engine.get("bridge")).get("settings_version"))
    seen = _int(engine.get("settings_version_seen"))
    return tr("设置版本：已写 {written}，引擎已读 {seen}").format(written=DASH if written is None else written,
                                                          seen=DASH if seen is None else seen)


# ------------------------------------------------------------------ 第二阶段：风险中心的四块（C-4）

RISK_MARGIN_TITLE = N_("保证金与敞口")
RISK_HOLDS_TITLE = N_("暂停新开的币")
RISK_EXCHANGE_TITLE = N_("交易所核对")
RISK_ACCOUNT_TITLE = N_("账户设置（只读）")
TOTAL_LEVERAGE_NOTE = N_("总杠杆 = 全账户名义 ÷ 总资金，不是交易所杠杆")
DRY_NO_MARGIN = N_("演练不模拟保证金（恒为 0）")
DRY_STOPS_NOTE = N_("演练：止损单由演练账簿模拟，只记录、不进暂停表")
HOLDS_CLEAR_NOTE = N_("由项目总开发师在服务器上解除：python -m dmr_kernel.cli clear-open-hold --symbol 合约代码")
MAPPING_VERIFIED = N_("已核实（{time}）")
MAPPING_VERIFIED_DRY = N_("已核实（演练账簿，不代表真实交易所）（{time}）")
MAPPING_UNVERIFIED = N_("未核实：引擎还没在交易所条件单里见过自己的止损单号，止损单缺失和条件单类外来单只记录、不暂停")
MAPPING_UNVERIFIED_COUNT = N_("（含单号对应关系未核实的 {n} 条）")
LEDGER_EXT_FAILED = N_("账本扩展列迁移失败：{error}（扩展信息不显示；交易、平仓不受影响）")
HOLD_ROW = N_("暂停原因：{reason}，自 {time}")
LISTING = N_("{n} 条：{items}")
LISTING_LIMIT = 5


def capacity_estimate(global_amount: Any, table: Any, slots: Any) -> Decimal | None:
    """满额名义的估算（m11，纯函数，偏高的上界，不需要名单）：候选金额 = 单币种表里的每一项（各算一次）加上全局单笔金额（可以重复取，
    代表其余所有币）；从大到小取 ``slots`` 个求和。全局金额或名额取不到时 None。例：全局 10、表 {A: 50, B: 30}、名额 3 → 90；名额 1 → 50。"""
    base, count = _dec(global_amount), _whole(slots)
    if base is None or count is None or count < 0:
        return None
    amounts = sorted((amount for amount in (_dec(v) for v in _map(table).values()) if amount is not None), reverse=True)
    total, picked = Decimal(0), 0
    for amount in amounts:
        if picked >= count or amount <= base:
            break
        total += amount
        picked += 1
    return total + base * (count - picked)


def _listing(texts: list[str]) -> str:
    """条数 + 前 5 个；没有就是「0」。"""
    if not texts:
        return "0"
    shown = tr("、").join(texts[:LISTING_LIMIT]) + ("…" if len(texts) > LISTING_LIMIT else "")
    return tr(LISTING).format(n=len(texts), items=shown)


def _side_short(code: Any) -> str:
    return _code(SIDE_SHORT_LABELS, code) if isinstance(code, str) else ""


def _symbol_side(symbol: Any, side: Any) -> str:
    return f"{_str(symbol) or DASH} {_side_short(side)}".strip()


def _margin_block(data: Mapping[str, Any], engine: Mapping[str, Any]) -> RiskBlock:
    exposure = _map(engine.get("exposure"))
    account = _map(data.get("account"))
    effective = effective_of(data)
    if engine.get("mode") == "dry" or exposure.get("margin_note") == "dry_not_simulated":
        used_text = usage_text = tr(DRY_NO_MARGIN)
    else:
        used = _dec(exposure.get("margin_used_est"))
        equity = _dec(account.get("equity")) if account.get("known") is not False else None
        used_text = _usdt(used)
        usage_text = f"{_fixed(used / equity * 100, 2)}%" if used is not None and equity is not None and equity > 0 else DASH
    capacity = capacity_estimate(effective.get("trade_notional_usdt"), effective.get(SYMBOL_AMOUNTS_KEY),
                                 effective.get("max_symbols"))
    basis, cap = _dec(engine.get("capital_basis")), _dec(effective.get("leverage_cap"))
    rows = (
        RiskRow(tr("已用保证金（估）"), used_text),
        RiskRow(tr("保证金占用率"), usage_text),
        RiskRow(tr("多头名义合计"), _usdt(exposure.get("long_notional"))),
        RiskRow(tr("空头名义合计"), _usdt(exposure.get("short_notional"))),
        RiskRow(tr("净名义"), _usdt(exposure.get("net_notional"))),
        RiskRow(tr("单笔金额 × 名额上限（估）"), _usdt(capacity)),
        RiskRow(tr("总资金 × 总杠杆上限（估）"), _usdt(basis * cap if basis is not None and cap is not None else None)),
    )
    return RiskBlock("margin", tr(RISK_MARGIN_TITLE), rows, tr(TOTAL_LEVERAGE_NOTE))


def _holds_block(engine: Mapping[str, Any], tz: tzinfo | None) -> RiskBlock:
    holds = engine.get("open_holds")
    if not isinstance(holds, list):
        rows: tuple[RiskRow, ...] = (RiskRow("", tr(NOT_SUPPORTED), "unknown"),)
    elif not _dicts(holds):
        rows = (RiskRow("", tr(NONE_TEXT), "ok"),)
    else:
        out = []
        for item in _dicts(holds):
            reasons = [r for r in item.get("reasons") if isinstance(r, str) and r] if isinstance(item.get("reasons"), list) else []
            if not reasons and _str(item.get("reason")):
                reasons = [item["reason"]]
            reason = tr("、").join(hold_reason_text(r) for r in reasons) or DASH
            out.append(RiskRow(_str(item.get("symbol")) or DASH,
                               tr(HOLD_ROW).format(reason=reason, time=fmt_time(item.get("since_ms"), tz)), "warn"))
        rows = tuple(out)
    return RiskBlock("holds", tr(RISK_HOLDS_TITLE), rows, tr(HOLDS_CLEAR_NOTE))


def _exchange_rows(stop_missing: Any, orders: Any, dry: bool, tz: tzinfo | None) -> list[RiskRow]:
    rows: list[RiskRow] = []
    if isinstance(stop_missing, list):
        items = _dicts(stop_missing)
        text = _listing([_symbol_side(i.get("symbol"), i.get("side")) for i in items])
        unverified = sum(1 for i in items if i.get("mapping") == "unverified")
        if unverified:
            text += tr(MAPPING_UNVERIFIED_COUNT).format(n=unverified)
        rows.append(RiskRow(tr("止损单缺失"), text, "danger" if items else "ok"))
    else:
        rows.append(RiskRow(tr("止损单缺失"), DASH, "unknown"))
    if not isinstance(orders, Mapping):
        for label in (N_("不是引擎的挂单"), N_("待撤的旧止损单"), N_("引擎在途单"), N_("止损单号对应关系"), N_("核对时间")):
            rows.append(RiskRow(tr(label), DASH, "unknown"))
        return rows
    foreign = _dicts(orders.get("foreign"))
    foreign_texts = [_symbol_side(i.get("symbol"), i.get("position_side")) if _side_short(i.get("position_side"))
                     else f"{_str(i.get('symbol')) or DASH} {_str(i.get('position_side')) or _str(i.get('side')) or ''}".strip()
                     for i in foreign]
    rows.append(RiskRow(tr("不是引擎的挂单"), _listing(foreign_texts), "danger" if foreign else "ok"))
    stale = _dicts(orders.get("stale_stops"))
    rows.append(RiskRow(tr("待撤的旧止损单"), _listing([_symbol_side(i.get("symbol"), i.get("side")) for i in stale]),
                        "warn" if stale else "ok"))
    inflight = _int(orders.get("inflight_count"))
    rows.append(RiskRow(tr("引擎在途单"), DASH if inflight is None else str(inflight)))
    mapping = orders.get("mapping")
    if mapping == "verified":
        # D-S-12：演练里自证用的是演练账簿自己发出的单号，必然显示已核实，不证明真实交易所的对应关系
        template = MAPPING_VERIFIED_DRY if dry else MAPPING_VERIFIED
        rows.append(RiskRow(tr("止损单号对应关系"), tr(template).format(time=fmt_time(orders.get("algo_id_verified_ms"), tz)), "ok"))
    elif mapping == "unverified":
        rows.append(RiskRow(tr("止损单号对应关系"), tr(MAPPING_UNVERIFIED), "warn"))
    else:
        rows.append(RiskRow(tr("止损单号对应关系"), DASH, "unknown"))
    if orders.get("read_ok") is False:
        rows.append(RiskRow(tr("核对时间"), tr("上一轮读取失败"), "warn"))
    else:
        rows.append(RiskRow(tr("核对时间"), fmt_time(orders.get("ok_ms"), tz)))
    return rows


def _exchange_block(engine: Mapping[str, Any], supported: bool, dry: bool, tz: tzinfo | None) -> RiskBlock:
    stop_missing, orders = engine.get("stop_missing"), engine.get("exchange_orders")
    if not supported:
        rows = [RiskRow("", tr(NOT_SUPPORTED), "unknown")]
    elif not isinstance(stop_missing, list) and not isinstance(orders, Mapping):
        rows = [RiskRow("", tr(NOT_CHECKED_YET), "unknown")]
    else:
        rows = _exchange_rows(stop_missing, orders, dry, tz)
    errors = _int(engine.get("ledger_errors"))
    rows.append(RiskRow(tr("账本错误次数"), DASH if errors is None else str(errors), "warn" if (errors or 0) > 0 else "info"))
    failed = _str(engine.get("ledger_ext_error"))
    if failed:
        rows.append(RiskRow("", tr(LEDGER_EXT_FAILED).format(error=failed), "warn"))
    return RiskBlock("exchange", tr(RISK_EXCHANGE_TITLE), tuple(rows), tr(DRY_STOPS_NOTE) if dry else "")


def _yes_no(value: Any, *, unset: str) -> str:
    if value is True:
        return tr("是")
    if value is False:
        return tr("否")
    return unset


def _account_config_block(engine: Mapping[str, Any], supported: bool) -> RiskBlock:
    config = engine.get("account_config")
    if not supported:
        rows: tuple[RiskRow, ...] = (RiskRow("", tr(NOT_SUPPORTED), "unknown"),)
    elif not isinstance(config, Mapping):
        rows = (RiskRow("", tr(NOT_CHECKED_YET), "unknown"),)
    else:
        status = config.get("status")
        if status == "ok":
            status_text, tone = "ok", "ok"
        elif status == "read_failed":
            status_text, tone = tr("读取失败"), "warn"
        elif status == "dry_not_checked":
            status_text, tone = tr(DRY_NOT_CHECKED), "info"
        else:
            status_text, tone = (str(status) if status not in (None, "") else DASH), "unknown"
        unset = tr(C.NOT_SET_RECORD_ONLY)
        expected = _map(config.get("expected"))
        leverage = _int(expected.get("leverage_max"))
        margin = _str(expected.get("margin_mode"))
        expect_text = tr("杠杆上限 {leverage} · 保证金模式 {margin} · 联合保证金 {multi}").format(
            leverage=unset if leverage is None else str(leverage),
            margin=_code(L.MARGIN_MODE_LABELS, margin) if margin else unset,
            multi=_yes_no(expected.get("multi_assets"), unset=unset))
        multi_unset = tr(DRY_NOT_CHECKED) if status == "dry_not_checked" else DASH
        rows = (
            RiskRow(tr("读取状态"), status_text, tone),
            RiskRow(tr("联合保证金"), _yes_no(config.get("multi_assets"), unset=multi_unset)),
            RiskRow(tr("期望值"), expect_text),
        )
    return RiskBlock("account_config", tr(RISK_ACCOUNT_TITLE), rows)


def stage2_risk_blocks(state: Any, *, tz: tzinfo | None = None) -> list[RiskBlock]:
    """风险中心第二阶段追加的四块（C-4），``RiskBlock.key`` 依次是 margin、holds、exchange、account_config。
    交易所核对、账户设置两块：``capabilities`` 为 null（旧引擎）时写「引擎版本还不支持」，不为空而键是 null 时写「还没核对」
    （引擎启动后第一轮结束才有，I-m6）。暂停表为 null 时同样写「引擎版本还不支持」。"""
    data = _map(state)
    engine = engine_of(data)
    supported = capabilities_of(data) is not None
    dry = engine.get("mode") == "dry"
    return [_margin_block(data, engine), _holds_block(engine, tz), _exchange_block(engine, supported, dry, tz),
            _account_config_block(engine, supported)]


# ------------------------------------------------------------------ 第二阶段：设置页的二次确认（WP-18，C-2 第 4、5 条）

CONFIRM_KEYS = ("trade_notional_usdt", "engine_capital_usdt", "trade_notional_max_usdt", "max_symbols", "engine_leverage_cap",
                "trade_notional_by_symbol", "engine_expected_leverage_max", "engine_expected_margin_mode",
                "engine_expected_multi_assets", "timeframe_short", "timeframe_long", "engine_long_program")
CONFIRM_TITLE = N_("确认修改 {label}")
CONFIRM_CHANGE = N_("原值 {old} → 新值 {new}")
CONFIRM_APPLIES = N_("生效：{applies}")
CONFIRM_MODE = N_("引擎当前模式：{mode}")
CONFIRM_ESTIMATE = N_("估算：{text}")
CONFIRM_SAVE = N_("确认保存")
CONFIRM_CLEAR = N_("确认清空")
CONFIRM_CANCELLED = N_("已取消，没有提交")
ESTIMATE_EACH = N_("每笔新开仓名义 {n} USDT；按名额上限 {slots} 个满额约 {total} USDT 名义")
ESTIMATE_TABLE = N_("共 {count} 个币单独设置，最高 {max} USDT")
ESTIMATE_UNAFFECTED = N_("单独设置了金额的 {count} 个币不跟着变（最高 {max} USDT）")
ESTIMATE_TOP = N_("按名额上限 {slots} 个、取生效金额最大的 {slots} 个币，满额约 {total} USDT 名义")
ESTIMATE_FULL = N_("满额约 {total} USDT 名义")
ESTIMATE_CAPITAL = N_("总资金取权益和 {capital} 里较小的一个；按总杠杆上限 {cap} 倍最多约 {total} USDT 名义")
ESTIMATE_BASIS = N_("总资金 {capital} × {cap} 倍 ≈ {total} USDT 名义上限")
ESTIMATE_MAX = N_("单笔金额（含单币种金额）都不能超过 {n} USDT")
ESTIMATE_EXPECTED = N_("填了以后，交易所设置不符或读不到的币不再新开仓；留空只记录展示")
ESTIMATE_TIMEFRAME = N_("没有持仓的币下一轮起用新周期，有持仓的币平仓后才换")
EXPECTED_KEYS = ("engine_expected_leverage_max", "engine_expected_margin_mode", "engine_expected_multi_assets")
LIVE_CONFIRM_DANGER = N_("将用真实资金按原策略自动下单")
LIVE_CONFIRM_SUMMARY = N_("参数：单笔 {notional} USDT · 投入资金 {capital} · 总杠杆上限 {cap} 倍 · 名额 {slots} · 模型 {model}")
LIVE_CONFIRM_ACK = N_("我已知晓")
LIVE_CONFIRM_AFTER = N_("确认之后，还要项目负责人在服务器上把引擎改成真实模式启动、重启引擎，再按「启动」")
FULL_EQUITY = N_("全部权益")


def needs_engine_confirm(row: Any) -> bool:
    """引擎模式下这一项「保存」「清空」之前要不要弹确认框（``CONFIRM_KEYS``）。调用方先判是不是引擎模式。"""
    return getattr(row, "key", None) in CONFIRM_KEYS


def _table_amounts(table: Any) -> list[Decimal]:
    return [amount for amount in (_dec(v) for v in _map(table).values()) if amount is not None]


def confirm_estimate(key: str, new_value: Any, state: Any) -> list[str]:
    """确认框的估算文字（§2.8，纯函数）：第一行前面由调用方加「估算：」，其余各行原样另起一行。数据取 ``/state`` 的
    ``engine.bridge.effective``、``account.equity``、``engine.capital_basis``；取不到的项不写（返回空表或少几行）。
    满额估算一律按「生效金额」算（m11，``capacity_estimate``）。"""
    data = _map(state)
    effective = effective_of(data)
    account = _map(data.get("account"))
    glob, slots = effective.get("trade_notional_usdt"), _whole(effective.get("max_symbols"))
    table = symbol_amounts_of(data)
    equity = _dec(account.get("equity")) if account.get("known") is not False else None
    cap = _dec(effective.get("leverage_cap"))
    lines: list[str] = []

    def each_or_top(amount: Any, amounts_table: Mapping[str, Any], count: int | None) -> None:
        total = capacity_estimate(amount, amounts_table, count)
        if total is None:
            return
        if _table_amounts(amounts_table):
            lines.append(tr(ESTIMATE_TOP).format(slots=count, total=fmt_money(total)))
        else:
            lines.append(tr(ESTIMATE_EACH).format(n=_plain(amount), slots=count, total=fmt_money(total)))

    if key == "trade_notional_usdt":
        each_or_top(new_value, table, slots)
        amounts = _table_amounts(table)
        if amounts:
            lines.append(tr(ESTIMATE_UNAFFECTED).format(count=len(amounts), max=_plain(max(amounts))))
    elif key == SYMBOL_AMOUNTS_KEY:
        new_table = new_value if isinstance(new_value, Mapping) else {}
        amounts = _table_amounts(new_table)
        if amounts:
            lines.append(tr(ESTIMATE_TABLE).format(count=len(amounts), max=_plain(max(amounts))))
        each_or_top(glob, new_table, slots)
    elif key == "max_symbols":
        count = _whole(new_value)
        total = capacity_estimate(glob, table, count)
        if total is not None:
            lines.append(tr(ESTIMATE_TOP).format(slots=count, total=fmt_money(total)) if _table_amounts(table)
                         else tr(ESTIMATE_FULL).format(total=fmt_money(total)))
    elif key == "engine_capital_usdt":
        capital = _dec(new_value)
        if capital is not None and cap is not None:
            base = min(capital, equity) if equity is not None else capital
            lines.append(tr(ESTIMATE_CAPITAL).format(capital=_plain(capital), cap=_plain(cap), total=fmt_money(base * cap)))
        elif capital is None and cap is not None and equity is not None:
            lines.append(tr(ESTIMATE_BASIS).format(capital=f"{tr(FULL_EQUITY)} {fmt_money(equity)}", cap=_plain(cap),
                                                   total=fmt_money(equity * cap)))
    elif key == "engine_leverage_cap":
        new_cap, basis = _dec(new_value), _dec(engine_of(data).get("capital_basis"))
        if new_cap is not None and basis is not None:
            lines.append(tr(ESTIMATE_BASIS).format(capital=fmt_money(basis), cap=_plain(new_cap), total=fmt_money(basis * new_cap)))
    elif key == "trade_notional_max_usdt":
        if _dec(new_value) is not None:
            lines.append(tr(ESTIMATE_MAX).format(n=_plain(new_value)))
    elif key in EXPECTED_KEYS:
        lines.append(tr(ESTIMATE_EXPECTED))
    elif key in ("timeframe_short", "timeframe_long"):
        lines.append(tr(ESTIMATE_TIMEFRAME))
    return lines


@dataclass(frozen=True)
class ConfirmView:
    """设置页确认框（C-2 第 4 条）的文字：标题、「原值 → 新值」、生效方式、引擎当前模式（真实用危险色）、估算各行、确认按钮文字。"""

    title: str
    change: str
    applies: str
    mode: str
    mode_tone: str  # danger（真实）/ info（演练）/ unknown
    estimates: tuple[str, ...]
    submit: str


def confirm_view(row: Any, new_value: Any, clearing: bool, state: Any) -> ConfirmView:
    """确认框的视图（纯函数）。原值、新值都用 ``configview.format_row_value``（可空布尔项的空值是「未设（只记录）」）。"""
    mode = engine_of(state).get("mode")
    mode_label = tr(ENGINE_MODE_LABELS[mode]) if mode in ENGINE_MODE_LABELS else tr("未知")
    estimates = confirm_estimate(getattr(row, "key", ""), None if clearing else new_value, state)
    lines = tuple([tr(CONFIRM_ESTIMATE).format(text=estimates[0]), *estimates[1:]] if estimates else [])
    return ConfirmView(
        title=tr(CONFIRM_TITLE).format(label=getattr(row, "label", "")),
        change=tr(CONFIRM_CHANGE).format(old=C.format_row_value(row, getattr(row, "value", None)),
                                         new=C.format_row_value(row, None if clearing else new_value)),
        applies=tr(CONFIRM_APPLIES).format(applies=getattr(row, "apply_text", "") or DASH),
        mode=tr(CONFIRM_MODE).format(mode=mode_label),
        mode_tone="danger" if mode == "live" else "info" if mode == "dry" else "unknown",
        estimates=lines,
        submit=tr(CONFIRM_CLEAR if clearing else CONFIRM_SAVE))


def live_confirm_summary(state: Any) -> str:
    """真实模式确认框、启动框里的参数摘要（C-2 第 5 条）：单笔、投入资金（空写「全部权益」）、总杠杆上限、名额、生效模型。"""
    data = _map(state)
    effective = effective_of(data)
    capital = effective.get("capital_usdt")
    if not effective:
        capital_text = DASH
    elif _dec(capital) is None:
        capital_text = tr(FULL_EQUITY)
    else:
        capital_text = f"{_plain(capital)} USDT"
    slots = _whole(effective.get("max_symbols"))
    active = _map(data.get("model")).get("active")
    return tr(LIVE_CONFIRM_SUMMARY).format(
        notional=_plain(effective.get("trade_notional_usdt")), capital=capital_text, cap=_plain(effective.get("leverage_cap")),
        slots=DASH if slots is None else slots, model=L.label_of(L.MODEL_LABELS, active) or DASH)


# ------------------------------------------------------------------ 第二阶段：启动对话框（C-3）

START_DRY_NOTE = N_("演练不需要口令")
START_LIVE_UNCONFIRMED = N_("真实模式确认现在是「否」：每一笔开仓都会被拒绝（live_not_confirmed）")


@dataclass(frozen=True)
class StartView:
    """引擎模式启动框顶部的模式徽标与真实模式的提示（C-3）。"""

    mode_text: str
    mode_tone: str  # warn（演练）/ danger（真实）/ unknown
    live: bool
    dry: bool
    summary: str  # 真实模式的参数摘要；其余空串
    unconfirmed: bool  # 真实模式而 bridge.effective.live_confirm 不是真


def start_view(state: Any) -> StartView:
    mode = engine_of(state).get("mode")
    text = tr(CONFIRM_MODE).format(mode=tr(ENGINE_MODE_LABELS[mode]) if mode in ENGINE_MODE_LABELS else tr("未知"))
    live = mode == "live"
    return StartView(mode_text=text, mode_tone="danger" if live else "warn" if mode == "dry" else "unknown", live=live,
                     dry=mode == "dry", summary=live_confirm_summary(state) if live else "",
                     unconfirmed=live and effective_of(state).get("live_confirm") is not True)


# ------------------------------------------------------------------ 第二阶段：总览、持仓页、名单页、逐笔页（C-5）

OVERVIEW_OP_NOTES = (
    N_("暂停新开仓 = 按「停止」：已有持仓照常止损和平仓（不要用改「真实模式确认」来暂停）"),
    N_("停止并清仓 = 「停止」并勾选同时全部平仓"),
    N_("紧急停止 = 一键全部平仓（引擎不在时走应急平仓通道）；只平引擎记录的仓，账户里引擎没记录的仓不在内"),
    N_("停引擎进程只由项目负责人在服务器上做；引擎停着时，持仓只剩交易所上已挂的止损单在保护"),
)
TRADES_COST_NOTE = N_("手续费、资金费「—」= 还不知道，不是 0")
POSITIONS_QUOTE_NOTE = N_("行情是引擎上一轮 {time} 的值")
POSITIONS_NO_MARKET_NOTE = N_("合约已不可交易：{symbols}（只提示，持仓照常由原策略管理）")
WATCHLIST_RULES_NOTE = N_("合约清单更新于 {time}")


def positions_notes(positions: Any, state: Any, *, tz: tzinfo | None = None) -> list[tuple[str, str, str]]:
    """持仓页页头的提示（键, 文字, 色调）：行情时刻（各项 ``quote_ms`` 的最大值）、``engine.anomalies`` 里的 ``held_no_market``。"""
    notes: list[tuple[str, str, str]] = []
    quotes = [ms for ms in (_int(item.get("quote_ms")) for item in _dicts(positions)) if ms is not None]
    if quotes:
        notes.append(("quote", tr(POSITIONS_QUOTE_NOTE).format(time=fmt_time(max(quotes), tz)), "info"))
    symbols = []
    for item in _dicts(engine_of(state).get("anomalies")):
        symbol = _str(item.get("symbol"))
        if item.get("kind") == "held_no_market" and symbol and symbol not in symbols:
            symbols.append(symbol)
    if symbols:
        notes.append(("no_market", tr(POSITIONS_NO_MARKET_NOTE).format(symbols=tr("、").join(symbols)), "warn"))
    return notes


def watchlist_notes(data: Any, state: Any, *, tz: tzinfo | None = None) -> list[tuple[str, str, str]]:
    """名单页页头的提示（键, 文字, 色调）：合约清单刷新时刻；``per_symbol_effective`` 不为真而单币种表不空时的警示。"""
    body = _map(data)
    notes: list[tuple[str, str, str]] = []
    refreshed = _int(body.get("rules_refreshed_ms"))
    if refreshed is not None:
        notes.append(("rules", tr(WATCHLIST_RULES_NOTE).format(time=fmt_time(refreshed, tz)), "info"))
    if body.get("per_symbol_effective") is not True and _table_amounts(symbol_amounts_of(state)):
        notes.append(("per_symbol", tr(SYMBOL_AMOUNTS_UNSUPPORTED), "warn"))
    return notes


def symbol_table_key(state: Any) -> tuple:
    """单币种表与能力标记的摘要（页面据此决定名单表、任务表要不要重画）。"""
    table = symbol_amounts_of(state)
    return (per_symbol_effective(state), tuple(sorted((str(k), str(v)) for k, v in table.items())))


# ------------------------------------------------------------------ 第二阶段：统计页（C-6）

ENGINE_STATS_GROUPS = ("program", "timeframe", "exit_reason", "day", "week", "month")  # 引擎分组下拉（R-20 ②）
ENGINE_STATS_GROUP_DEFAULT = "program"
STATS_DRY_NOTE = N_("演练：全部是估算，未扣手续费和资金费，没有滑点，止损单不触发")
STATS_LIVE_NOTE = N_("真实：实际 {actual} 笔、估算 {estimate} 笔；手续费未知 {fee} 笔、资金费未知 {funding} 笔")
STATS_UNREALIZED_NOTE = N_("未实现盈亏不含平仓手续费和未结算的资金费")
STATS_EXTRA_TITLE = N_("资金与执行")
STATS_NET_RETURN_NOTE = N_("净收益率的资金口径待项目负责人确认（OD-20），暂按区间起点的总资金")
STATS_EXEC_DRY_NOTE = N_("演练的成交价是模拟的，偏差只反映取价时刻不同")
STATS_EXTRA_ROWS = (
    ("profit_factor", N_("利润因子")), ("max_loss_streak", N_("最长连续亏损")), ("max_drawdown", N_("逐笔最大回撤（USDT）")),
    ("max_equity_drawdown_pct", N_("权益最大回撤")), ("net_return_pct", N_("区间净收益率")), ("avg_capital_usage", N_("平均资金使用率")),
)
EXECUTION_COLUMNS = (("category", N_("类别")), ("count", N_("笔数")), ("slippage", N_("滑点（基点，不利为正）")),
                     ("sent", N_("触发→发出")), ("report", N_("触发→回报")))
EXECUTION_SUMMARY = N_("均值 {mean} · 中位 {p50} · 90 分位 {p90}")
DERIVED_KERNEL_SUB = N_("内核按所选区间的全部已平仓交易计算")


def engine_mode(state: Any) -> str | None:
    """``/state.engine.mode``：``dry`` / ``live``；其余 None。"""
    mode = engine_of(state).get("mode")
    return mode if mode in ENGINE_MODE_LABELS else None


def _count_text(value: Any) -> str:
    number = _int(value)
    return DASH if number is None else str(number)


def stats_kernel_note(state: Any, stats: Any) -> str | None:
    """统计页「口径说明」第一条在引擎模式下的文字（C-6 第 1 条）：演练 / 真实（取 ``/stats.engine_cost``）；模式未知时 None（照原文）。"""
    mode = engine_mode(state)
    if mode == "dry":
        return tr(STATS_DRY_NOTE)
    if mode == "live":
        cost = _map(_map(stats).get("engine_cost"))
        return tr(STATS_LIVE_NOTE).format(actual=_count_text(cost.get("actual_count")),
                                          estimate=_count_text(cost.get("estimate_count")),
                                          fee=_count_text(cost.get("fee_unknown_count")),
                                          funding=_count_text(cost.get("funding_unknown_count")))
    return None


def engine_extra_of(stats: Any) -> Mapping[str, Any] | None:
    """``/stats.engine_extra``（控制器存下的第一份统计响应里的）；没有是 None（「资金与执行」面板不显示）。"""
    extra = _map(stats).get("engine_extra")
    return extra if isinstance(extra, Mapping) else None


def _pct(value: Any) -> str:
    number = _dec(value)
    return DASH if number is None else f"{_fixed(number, 2)}%"


def engine_extra_rows(extra: Any) -> list[tuple[str, str, str]]:
    """「资金与执行」面板的数字（键, 标签, 文字）。``avg_capital_usage`` 是比值，换算成百分比显示（K-C-6）；
    ``max_equity_drawdown_pct``、``net_return_pct`` 内核已经是百分数。"""
    data = _map(extra)
    streak = _int(data.get("max_loss_streak"))
    usage = _dec(data.get("avg_capital_usage"))
    texts = {
        "profit_factor": _fixed(data.get("profit_factor"), 2),
        "max_loss_streak": trn("{n} 笔", streak).format(n=streak) if streak is not None else DASH,
        "max_drawdown": fmt_money(data.get("max_drawdown")) if _dec(data.get("max_drawdown")) is not None else DASH,
        "max_equity_drawdown_pct": _pct(data.get("max_equity_drawdown_pct")),
        "net_return_pct": _pct(data.get("net_return_pct")),
        "avg_capital_usage": _pct(usage * 100 if usage is not None else None),
    }
    return [(key, tr(label), texts[key]) for key, label in STATS_EXTRA_ROWS]


def _summary_text(summary: Any, fmt: Any) -> str:
    data = _map(summary)
    values = [data.get(name) for name in ("mean", "p50", "p90")]
    if all(_dec(v) is None for v in values):
        return DASH
    mean, p50, p90 = (fmt(v) for v in values)
    return tr(EXECUTION_SUMMARY).format(mean=mean, p50=p50, p90=p90)


def execution_rows(extra: Any) -> list[dict]:
    """执行偏差表（开仓 / 平仓 × 笔数、滑点均值 / 中位 / 90 分位、触发→发出、触发→回报）。"""
    execution = _map(_map(extra).get("execution"))
    rows = []
    for category in ("open", "close"):
        item = _map(execution.get(category))
        rows.append({"category": _code(ORDER_KIND_LABELS, category), "count": _count_text(item.get("count")),
                     "slippage": _summary_text(item.get("slippage_bps"), lambda v: _fixed(v, 2)),
                     "sent": _summary_text(item.get("sent_latency_ms"), _seconds),
                     "report": _summary_text(item.get("report_latency_ms"), _seconds)})
    return rows


def engine_derived_texts(extra: Any) -> dict[str, dict[str, str]]:
    """引擎模式下「派生指标」块里的最大回撤、最长连续亏损：直接显示内核 ``engine_extra`` 的数值（全区间，不再按前 1000 笔重算，
    C-6 第 4 条）。写法同缺省模式（回撤显示为负数）；取不到显示「—」。"""
    data = _map(extra) if isinstance(extra, Mapping) else None
    empty = {"value": DASH, "sub": "", "tone": "neutral"}
    if data is None:
        return {"max_drawdown": dict(empty), "streak": dict(empty)}
    out: dict[str, dict[str, str]] = {}
    drawdown = _dec(data.get("max_drawdown"))
    if drawdown is None:
        out["max_drawdown"] = dict(empty)
    else:
        shown = -abs(drawdown)
        out["max_drawdown"] = {"value": fmt_money(shown), "sub": tr(DERIVED_KERNEL_SUB),
                               "tone": A.tone_of_sign(A.money_sign(shown)) if shown != 0 else "flat"}
    streak = _int(data.get("max_loss_streak"))
    out["streak"] = ({"value": trn("{n} 笔", streak).format(n=streak), "sub": tr(DERIVED_KERNEL_SUB), "tone": "neutral"}
                     if streak is not None else dict(empty))
    return out


def engine_group_rows(stats: Any) -> tuple[str | None, list[dict]]:
    """引擎分组面板：控制器存下的 ``engine_groups``（``{"by": 分组方式, "groups": [...]}``）→（分组方式, 表格行）。"""
    block = _map(_map(stats).get("engine_groups"))
    by = block.get("by") if block.get("by") in ENGINE_STATS_GROUPS else None
    return by, T.stats_group_rows(block.get("groups"), by or "")


__all__ += [
    "CONFIRM_KEYS", "ConfirmView", "ENGINE_STATS_GROUPS", "HOLD_REASON_LABELS", "OVERVIEW_OP_NOTES", "StartView",
    "capabilities_of", "capacity_estimate", "confirm_estimate", "confirm_view", "engine_derived_texts", "engine_extra_of",
    "engine_extra_rows", "engine_group_rows", "engine_mode", "execution_rows", "hold_reason_text", "live_confirm_summary",
    "needs_engine_confirm", "notional_text", "per_symbol_effective", "positions_notes", "settings_version_text",
    "stage2_risk_blocks", "start_view", "stats_kernel_note", "symbol_amounts_of", "symbol_amounts_unsupported",
    "symbol_table_key", "watchlist_notes",
]

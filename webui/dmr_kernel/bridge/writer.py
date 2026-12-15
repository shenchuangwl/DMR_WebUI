"""桥接写入（第 4 层 bridge；引擎模式专用）：内核往桥接目录写的三样东西。

- ``settings.json``：恰好 17 个键（第二阶段在原 13 个之后追加 4 个，约定 §2.1）。取值集中在 ``engine_values`` 一个函数里；某一项不合格时文件照写，
  开仓闸强制写成 ``stopped``，不合格的那一项用上一次写成的合格值（没有就用 ``SAFE_DEFAULTS``）。
  这样「关闸」永远能立刻送到引擎，不合格的值不会生效。``live_confirm`` 只有配置项 ``engine_live_confirm`` 恰好是 ``True`` 时才写真，读不到、不是布尔一律写 ``False``。
- ``watchlist.json``：名单是否有效只有一个出口 ``WatchlistSource.observe()``，文件、名单页、状态条共用它的结论。
  临时故障（接口不可达、HTTP 错误）时已采用的快照在有效期内继续有效；平台明确说无效、名单被拒收之后，这份快照
  就算作废，后面的临时故障不会让它恢复有效，要等名单同步重新采用一份（``next_voided``）。
- 指令文件 ``control/commands/{序号:06d}-{操作号}.json`` 和回执的读取（``CommandChannel``）。

写文件一律是「同目录临时文件 + ``os.replace``」（``atomic_write_json``），读的一方读不到半截内容；它是阻塞操作，
一律经 ``asyncio.to_thread`` 调用。文件格式、临时文件的命名、指令序号的取法都和引擎一侧的读取器、替身内核逐条对应。
写入器任何情况下都不把异常抛给调度器或事件总线。
"""
from __future__ import annotations

import asyncio
import fcntl
import itertools
import json
import logging
import math
import os
import re
from collections.abc import Awaitable, Callable
from collections.abc import Mapping  # 第二阶段：单币种金额表的类型判断；单列一行，上一行不动
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from dmr_kernel.alerts.notifier import Notifier
from dmr_kernel.bridge import BridgeLayout, command_op_id, to_engine_symbol
from dmr_kernel.core.clock import Clock
from dmr_kernel.core.configdefs import TIMEFRAMES
from dmr_kernel.core.events import ConfigChanged, Event, EventBus, ListSnapshotUpdated, ModelStateChanged, Subscription
from dmr_kernel.core.modelstate import ModelStateService, ModelStateSnapshot
from dmr_kernel.core.types import AlertLevel
from dmr_kernel.exchange.rules import InstrumentRules
from dmr_kernel.ledger import repo_audit
from dmr_kernel.ledger.writer import Ledger

log = logging.getLogger(__name__)

__all__ = [
    "ACK_POLL_S", "ACK_WAIT_S", "COMMAND_KINDS", "EXPIRY_MARGIN_S", "NOTIONAL_MAX", "NOTIONAL_MIN", "SAFE_DEFAULTS",
    "TRANSIENT_REASON_PREFIXES", "BridgeValues", "BridgeWriter", "CommandChannel", "SentCommand", "WatchlistSource",
    "atomic_write_json", "engine_values", "is_transient_reason", "next_voided", "watchlist_content",
]


# ====================================================================== 原子写

_TMP_SEQ = itertools.count()


def atomic_write_json(path: Path, obj: Any) -> None:
    """先写同目录的临时文件再改名。失败时删掉临时文件，把异常抛给调用方。阻塞操作，经 ``asyncio.to_thread`` 调用。

    临时文件名是 ``.<目标文件名>.<进程号>.<序号>.tmp``：以 ``.`` 开头并且不以 ``.json`` 结尾，引擎列指令目录时会跳过它。"""
    target = os.path.abspath(os.fspath(path))
    directory = os.path.dirname(target)
    os.makedirs(directory, exist_ok=True)
    tmp = os.path.join(directory, f".{os.path.basename(target)}.{os.getpid()}.{next(_TMP_SEQ)}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_json(path: Path) -> Any:
    """读一个 JSON 文件；不存在、读不了、不是合法 JSON 都返回 None。阻塞操作。"""
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
        return json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


# ====================================================================== settings.json 的取值


@dataclass(frozen=True)
class BridgeValues:
    """settings.json 里除 ``written_ms``、``settings_version`` 以外的 15 项，字段名同 JSON 键、顺序同文件里的顺序。

    末尾 4 项是第二阶段加的（约定 §2.1，对引擎全部可选）：单币种金额表在这里是按代码排序的二元组（可哈希），
    写进文件时换成对象（``_document_values``）。"""

    gate: str
    model: str
    trade_notional_usdt: float
    capital_usdt: float | None
    timeframe_short: str
    timeframe_long: str
    max_symbols: int
    leverage_cap: float
    live_confirm: bool
    long_program: bool
    kernel_boot_id: str
    trade_notional_by_symbol: tuple[tuple[str, float], ...] = ()
    expected_leverage_max: int | None = None
    expected_margin_mode: str | None = None
    expected_multi_assets: bool | None = None


def _document_values(values: BridgeValues) -> dict[str, Any]:
    """``asdict`` 之后把单币种金额表换成对象 ``{代码: 金额}``（文件里是对象，不是二元组列表），其余原样。
    设置文件和审计的 ``before``/``after`` 都用它：审计的 ``after`` 因此仍等于文件内容去掉两个头键。"""
    document = asdict(values)
    document["trade_notional_by_symbol"] = {code: amount for code, amount in values.trade_notional_by_symbol}
    return document


NOTIONAL_MIN = Decimal("6")
NOTIONAL_MAX = Decimal("100")
# ↑ 现在是单笔金额上限的后备值：配置项 trade_notional_max_usdt 读不到或不合格时按它把关（见 _notional_limit）
SAFE_DEFAULTS = {"trade_notional_usdt": 10.0, "timeframe_short": "30m", "timeframe_long": "2h", "max_symbols": 1,
                 "leverage_cap": 1.0}
#                 某一项不合格、又没有「上一次写成的合格值」可用时才用

_ENGINE_MODELS = ("m1", "m2")
_DEFAULT_NOTIONAL = Decimal("10")   # 配置里是空时写给引擎的单笔金额
_MAX_SYMBOLS_LIMIT = 35
_NOTIONAL_MAX_RANGE = (Decimal("6"), Decimal("10000"))    # 配置项 trade_notional_max_usdt 自己的允许范围
_LEVERAGE_CAP_RANGE = (Decimal("1"), Decimal("10"))       # 配置项 engine_leverage_cap 的允许范围
_CAPITAL_MIN = Decimal("0.01")                            # 配置项 engine_capital_usdt 的下限（没有上限）
_SYMBOL_AMOUNTS_MAX = 200                                 # 第二阶段：单币种金额表最多多少项（同 configdefs、引擎）
_EXPECTED_LEVERAGE_RANGE = (1, 125)                       # 第二阶段：期望的交易所杠杆上限
_MARGIN_MODES = ("cross", "isolated")


def _finite_decimal(raw: Any) -> Decimal | None:
    """``raw`` 是有限的数（Decimal、int、float，不含布尔）就换成 Decimal，否则 None。不抛异常。"""
    if isinstance(raw, bool) or not isinstance(raw, (Decimal, int, float)):
        return None
    try:
        amount = Decimal(str(raw))
    except Exception:
        return None
    return amount if amount.is_finite() else None


def _notional_limit(config_get: Callable[[str], Any]) -> tuple[Decimal, str | None]:
    """单笔金额的上限 ``(上限, 说明)``：配置项 ``trade_notional_max_usdt`` 的现值；读不到，或不是 6 到 10000 之间的数时，
    上限按 ``NOTIONAL_MAX``，说明里写原因（合格时说明是 None）。不抛异常。"""
    low, high = _NOTIONAL_MAX_RANGE
    try:
        raw = config_get("trade_notional_max_usdt")
    except Exception as exc:
        return NOTIONAL_MAX, f"读不到配置项 trade_notional_max_usdt（{type(exc).__name__}）"
    limit = _finite_decimal(raw)
    if limit is None or not low <= limit <= high:
        return NOTIONAL_MAX, f"单笔金额上限 {raw!r} 不是 {low} 到 {high} 之间的数，单笔金额按 {NOTIONAL_MAX} USDT 的上限把关"
    return limit, None


def engine_values(*, snapshot: ModelStateSnapshot, config_get: Callable[[str], Any], kernel_boot_id: str,
                  last_good: BridgeValues | None = None) -> tuple[BridgeValues, list[str]]:
    """算出要写给引擎的 15 项值（第二阶段在原 11 项之后加 4 项）。纯函数，不抛异常。返回（要写的值, 不合格项的中文说明列表）。

    逐项判断：合格就用现值；不合格就用 ``last_good`` 里的同名值，``last_good`` 是 None 时用 ``SAFE_DEFAULTS``
    （模型不合格时用 ``m1``）。说明列表非空时，返回值里的 ``gate`` 一律是 ``stopped``。
    「不合格」还包括 ``config_get`` 抛异常、返回的类型不对。两个周期当作一组：任何一个不合格，两个都取回退值。

    取自配置的另外四项：投入资金 ``engine_capital_usdt``（空就是空；不合格时回退到 ``last_good``，没有就是空）、
    总杠杆上限 ``engine_leverage_cap``（不合格时回退到 ``last_good``，没有就是 1 倍）、真实模式确认
    ``engine_live_confirm`` 和启用长周期程序 ``engine_long_program``（配置恰好是 ``True`` 才写真；读不到、不是布尔
    一律写 ``False`` 并记说明，**不**回退到 ``last_good``）。单笔金额的上限取配置项 ``trade_notional_max_usdt``。

    第二阶段的四项（K-2 第 2 条）：单币种金额表 ``trade_notional_by_symbol``（空当 ``{}``；任何一项代码引擎不认、金额不在
    6 到单笔金额上限之间 → 记说明、回退到 ``last_good``，没有就是空表）和三个期望值（空就是空；不合格记说明、回退）。
    读不到同样记说明（不当作「未设」）。"""
    problems: list[str] = []

    def fallback(name: str) -> Any:
        return getattr(last_good, name) if last_good is not None else SAFE_DEFAULTS[name]

    def config(key: str) -> tuple[Any, bool]:
        try:
            return config_get(key), True
        except Exception as exc:
            problems.append(f"读不到配置项 {key}（{type(exc).__name__}）")
            return None, False

    try:
        model = str(snapshot.active_model.value)
    except Exception:
        model = ""
    if model not in _ENGINE_MODELS:
        problems.append(f"生效模型是 {model or '未知'}，引擎模式只支持模型一、模型二")
        model = last_good.model if last_good is not None else "m1"

    notional_max, limit_problem = _notional_limit(config_get)
    if limit_problem is not None:
        problems.append(limit_problem)
    raw, ok = config("trade_notional_usdt")
    notional = fallback("trade_notional_usdt")
    if ok:
        if raw is None:
            raw = _DEFAULT_NOTIONAL
        if isinstance(raw, bool) or not isinstance(raw, (Decimal, int, float)):
            problems.append(f"单笔金额的类型不对（{type(raw).__name__}）")
        else:
            amount = Decimal(str(raw))
            if not amount.is_finite() or not NOTIONAL_MIN <= amount <= notional_max:
                problems.append(f"单笔金额 {raw} 不在 {NOTIONAL_MIN} 到 {notional_max} USDT 之间")
            else:
                notional = float(amount)

    short, short_ok = config("timeframe_short")
    long_, long_ok = config("timeframe_long")
    if short_ok and long_ok:
        if not isinstance(short, str) or short not in TIMEFRAMES:
            problems.append(f"短周期 {short!r} 不在允许的周期里")
            short_ok = False
        if not isinstance(long_, str) or long_ not in TIMEFRAMES:
            problems.append(f"长周期 {long_!r} 不在允许的周期里")
            long_ok = False
        if short_ok and long_ok and TIMEFRAMES.index(long_) <= TIMEFRAMES.index(short):
            problems.append(f"长周期 {long_} 没有排在短周期 {short} 之后")
            long_ok = False
    if not (short_ok and long_ok):
        short, long_ = fallback("timeframe_short"), fallback("timeframe_long")

    max_symbols, ok = config("max_symbols")
    if ok and (not _is_int(max_symbols) or not 1 <= max_symbols <= _MAX_SYMBOLS_LIMIT):
        problems.append(f"持仓合约数上限 {max_symbols!r} 不在 1 到 {_MAX_SYMBOLS_LIMIT} 之间")
        ok = False
    if not ok:
        max_symbols = fallback("max_symbols")

    raw, ok = config("engine_capital_usdt")
    capital = last_good.capital_usdt if last_good is not None else None
    if ok:
        amount = _finite_decimal(raw)
        if raw is None:
            capital = None                                   # 空 = 用全部账户权益
        elif amount is not None and amount >= _CAPITAL_MIN and 0 < float(amount) < math.inf:
            capital = float(amount)
        else:
            problems.append(f"投入资金 {raw!r} 不是空也不是正数（要填就不能小于 {_CAPITAL_MIN} USDT）")

    raw, ok = config("engine_leverage_cap")
    leverage_cap = fallback("leverage_cap")
    if ok:
        amount = _finite_decimal(raw)
        if amount is not None and _LEVERAGE_CAP_RANGE[0] <= amount <= _LEVERAGE_CAP_RANGE[1]:
            leverage_cap = float(amount)
        else:
            problems.append(f"总杠杆上限 {raw!r} 不在 {_LEVERAGE_CAP_RANGE[0]} 到 {_LEVERAGE_CAP_RANGE[1]} 倍之间")

    # 第二阶段（约定 §2.1、K-2 第 2 条）：投入资金之后、两个开关之前取四个新键。读不到（config 已记说明）照现有口径算
    # 不合格；不把 KeyError 当「未设」——单币种表读不到时退回全局金额会让个别币的金额变大
    by_symbol = _bs_fallback(last_good, "trade_notional_by_symbol", ())
    raw, ok = config("trade_notional_by_symbol")
    if ok:
        table, problem = _symbol_table(raw, notional_max)
        if problem is None:
            by_symbol = table
        else:
            problems.append(problem)
    expected_leverage = _bs_fallback(last_good, "expected_leverage_max", None)
    raw, ok = config("engine_expected_leverage_max")
    if ok:
        if raw is None:
            expected_leverage = None
        elif _is_int(raw) and _EXPECTED_LEVERAGE_RANGE[0] <= raw <= _EXPECTED_LEVERAGE_RANGE[1]:
            expected_leverage = raw
        else:
            problems.append(f"期望的交易所杠杆上限 {raw!r} 不合格")
    expected_margin = _bs_fallback(last_good, "expected_margin_mode", None)
    raw, ok = config("engine_expected_margin_mode")
    if ok:
        if raw is None or (isinstance(raw, str) and raw in _MARGIN_MODES):
            expected_margin = raw
        else:
            problems.append(f"期望的保证金模式 {raw!r} 不合格")
    expected_multi = _bs_fallback(last_good, "expected_multi_assets", None)
    raw, ok = config("engine_expected_multi_assets")
    if ok:
        if raw is None or isinstance(raw, bool):
            expected_multi = raw
        else:
            problems.append(f"期望的联合保证金 {raw!r} 不合格")

    # 两个开关：配置恰好是 True 才写真。读不到（上面已记说明）、不是布尔：写 False 并记说明，不用 last_good
    raw, ok = config("engine_live_confirm")
    live_confirm = ok and raw is True
    if ok and not isinstance(raw, bool):
        problems.append(f"真实模式确认的类型不对（{type(raw).__name__}），按「否」写出")
    raw, ok = config("engine_long_program")
    long_program = ok and raw is True
    if ok and not isinstance(raw, bool):
        problems.append(f"启用长周期程序的类型不对（{type(raw).__name__}），按「否」写出")

    try:
        can_open = bool(snapshot.can_open(snapshot.active_model)[0])
    except Exception:
        can_open = False
    values = BridgeValues(
        gate="running" if can_open and not problems else "stopped",
        model=model,
        trade_notional_usdt=notional,
        capital_usdt=capital,
        timeframe_short=short,
        timeframe_long=long_,
        max_symbols=max_symbols,
        leverage_cap=leverage_cap,
        live_confirm=live_confirm is True,
        long_program=long_program is True,
        kernel_boot_id=kernel_boot_id,
        trade_notional_by_symbol=by_symbol,
        expected_leverage_max=expected_leverage,
        expected_margin_mode=expected_margin,
        expected_multi_assets=expected_multi,
    )
    return values, problems


def _bs_fallback(last_good: BridgeValues | None, name: str, default: Any) -> Any:
    """第二阶段四个新键的回退值：``last_good`` 里的同名值，没有就用缺省（单币种表 ``()``、期望值 ``None``）。"""
    return getattr(last_good, name) if last_good is not None else default


def _symbol_table(raw: Any, notional_max: Decimal) -> tuple[tuple[tuple[str, float], ...], str | None]:
    """单币种金额表的第二道防线（第一道是 ``PUT /config`` 时的校验）：合格返回（按代码排序的二元组, None），
    否则返回（(), 中文说明）。配置值为空当 ``{}``。金额只校验、不放大。"""
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        return (), f"单币种金额的类型不对（{type(raw).__name__}）"
    if len(raw) > _SYMBOL_AMOUNTS_MAX:
        return (), f"单币种金额超过 {_SYMBOL_AMOUNTS_MAX} 项"
    good: list[tuple[str, float]] = []
    bad: list[str] = []
    for code, amount in raw.items():
        number = _finite_decimal(amount)
        if (not isinstance(code, str) or to_engine_symbol(code) is None or number is None
                or not NOTIONAL_MIN <= number <= notional_max or not math.isfinite(float(number))):
            bad.append(str(code))
        else:
            good.append((code, float(number)))
    if bad:
        shown = "、".join(bad[:10])
        return (), (f"单币种金额里 {shown} 不合格（合约代码引擎不认，或金额不在 {NOTIONAL_MIN} 到 {notional_max} USDT 之间）")
    return tuple(sorted(good)), None


# ====================================================================== watchlist.json 的内容

TRANSIENT_REASON_PREFIXES = ("接口不可达", "HTTP ")

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")   # 引擎判业务日期写法的规则


def is_transient_reason(reason: str) -> bool:
    """``reason`` 以 ``TRANSIENT_REASON_PREFIXES`` 里的某一段开头（名单同步写的「接口不可达」「HTTP 状态码」）。
    不是字符串返回 False。"""
    return isinstance(reason, str) and reason.startswith(TRANSIENT_REASON_PREFIXES)


def next_voided(view: Any, voided: tuple[int, str] | None) -> tuple[int, str] | None:
    """按这一次看到的名单视图算出新的作废状态 ``(被作废的快照编号, 作废时的原因)``。纯函数。

    只看视图，不看合约清单有没有读到、业务日期、成员是否合格：作废的记录和有效规则里谁先命中无关。"""
    if view is None or view.snapshot_id is None:
        return None                               # a：手里没有带编号的已采用快照
    if view.valid:
        return None                               # b：最近一次拉取被采用，手里是新采用的一份
    if voided is not None and voided[0] == view.snapshot_id:
        return voided                             # c：原样保留，原因留着第一次作废时的
    if is_transient_reason(view.reason):
        return None                               # d：临时故障不作废（旧记录指的是另一份快照，随之清掉）
    return view.snapshot_id, view.reason          # e：最近一次拉取失败，原因不是临时故障


def _member_problem(member: Any, seen: set[str]) -> str | None:
    """成员合格返回 None，否则返回原因。合格：首次入选时间是整数、币种换得成引擎的写法、分数是有限数。"""
    symbol = getattr(member, "symbol", None)
    if to_engine_symbol(symbol) is None:
        return "币种写法引擎不认"
    if symbol in seen:
        return "币种重复"
    if not _is_int(getattr(member, "first_selected_ms", None)):
        return "缺少首次入选时间"
    try:
        score = float(getattr(member, "score", None))
    except (TypeError, ValueError, ArithmeticError):
        return "分数无效"
    if not math.isfinite(score):
        return "分数无效"
    return None


def _member_item(member: Any) -> dict[str, Any]:
    direction = getattr(member, "direction", None)
    return {"symbol": member.symbol, "first_selected_ms": member.first_selected_ms,
            "direction": str(getattr(direction, "value", direction)), "score": float(member.score)}


def watchlist_content(view: Any, *, rules_loaded: bool, now_ms: int, voided: tuple[int, str] | None = None) -> dict:
    """名单视图 → watchlist.json 的内容（不含 ``written_ms``）。纯函数。``voided`` 只影响临时故障那两行。

    返回 ``{"valid", "reason", "business_date", "valid_until_ms", "members", "_malformed"}``：``members`` 只含合格的成员，
    已按（首次入选时间, 分数高的在前, 币种）排好；``_malformed`` 是 ``[(币种代码, 原因)…]``，给 /watchlist 的
    ``rejected`` 用，写文件前去掉这个键。"""

    def content(valid: bool, reason: Any, members: list[dict], *, business_date: Any = None,
                valid_until_ms: int = 0, malformed: list[tuple[str, str]] | None = None) -> dict:
        return {"valid": valid, "reason": reason, "business_date": business_date, "valid_until_ms": valid_until_ms,
                "members": members, "_malformed": list(malformed or [])}

    if view is None:                                                     # 0 没有名单同步
        return content(False, "list_sync_unavailable", [])

    reason = view.reason
    raw_date = view.business_date
    date_ok = isinstance(raw_date, str) and bool(_DATE_RE.match(raw_date))
    business_date = raw_date if date_ok else None                        # 写法不对的日期一律写 null，文件才不会被引擎判成损坏
    until = view.valid_until_ms if _is_int(view.valid_until_ms) else None
    good: list[dict] = []
    malformed: list[tuple[str, str]] = []
    seen: set[str] = set()
    for member in view.members or ():
        problem = _member_problem(member, seen)
        if problem is None:
            seen.add(member.symbol)
            good.append(_member_item(member))
        else:
            malformed.append((str(getattr(member, "symbol", None)), problem))
    good.sort(key=lambda m: (m["first_selected_ms"], -m["score"], m["symbol"]))
    base = {"business_date": business_date, "valid_until_ms": until or 0, "malformed": malformed}

    if view.snapshot_id is None:                                         # 1 还没有采用过任何名单
        return content(False, reason, [], **base)
    if until is None or now_ms >= until:                                 # 2 采用的快照已过期
        return content(False, reason, [], **base)
    if isinstance(raw_date, str) and not date_ok:                        # 3 业务日期的写法不对
        return content(False, "business_date_malformed", good, **base)
    today = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    if business_date != today:                                           # 4 业务日期是空，或不是当前 UTC 日期
        return content(False, "business_date_not_today", good, **base)
    if not rules_loaded:                                                 # 5 合约清单还没有读到
        return content(False, "instrument_rules_unavailable", [], **base)
    if malformed:                                                        # 6 有不合格的成员
        return content(False, f"member_malformed:{len(malformed)}", good, **base)
    if voided is not None:                                               # 8 手里这份快照已被作废
        text = voided[1]
        if reason and reason != text:
            text = f"{text}；最近一次：{reason}"
        return content(False, text, good, **base)
    if not view.valid:
        if is_transient_reason(reason):                                  # 7 临时故障：名单还有效，但最近一次没拉到
            return content(True, reason, good, **base)
        return content(False, reason, good, **base)                      # 8 最近一次拉取失败，原因不是临时故障
    return content(True, None, good, **base)                             # 9 最近一次拉取被采用


class WatchlistSource:
    """名单判定的唯一出口。全进程一个：装配层造好，同一个对象交给写入器和门面（``EngineBridge.lists``）。"""

    def __init__(self, *, list_view: Callable[[], Any], rules: InstrumentRules, clock: Clock) -> None:
        self._list_view = list_view      # 返回 ListView 或 None（没有名单同步时）
        self._rules = rules
        self._clock = clock
        self._voided: tuple[int, str] | None = None

    def observe(self) -> tuple[dict, Any]:
        """取一次名单视图，更新作废状态，生成内容。返回（内容, 视图）。

        同步函数，函数体里没有 await：作业、写入器、请求三方同时用也不会读到更新了一半的状态。"""
        try:
            view = self._list_view()
        except Exception:
            log.exception("取名单视图时出错，这一次按没有名单同步处理（作废状态不动）")
            view = None
        else:
            self._voided = next_voided(view, self._voided)
        content = watchlist_content(view, rules_loaded=bool(self._rules.all()), now_ms=self._clock.now_ms(),
                                    voided=self._voided)
        return content, view

    @property
    def voided(self) -> tuple[int, str] | None:
        """``(被作废的快照编号, 作废时的原因)``；没有是 None。"""
        return self._voided

    @property
    def rules(self) -> InstrumentRules:
        """第二阶段 K-2 第 7 条：构造时给的合约清单（监视和名单页取它的刷新时刻 ``refreshed_ms``）。只读。"""
        return self._rules


# ====================================================================== 写入器

CONFIG_KEYS = ("trade_notional_usdt", "timeframe_short", "timeframe_long", "max_symbols",    # 这些配置项变了才重写
               "engine_capital_usdt", "engine_leverage_cap", "trade_notional_max_usdt", "engine_live_confirm",
               "engine_long_program",
               "trade_notional_by_symbol", "engine_expected_leverage_max", "engine_expected_margin_mode",  # 第二阶段
               "engine_expected_multi_assets")
_SETTINGS_KEYS = ("written_ms", "settings_version", "gate", "model", "trade_notional_usdt", "capital_usdt",
                  "timeframe_short", "timeframe_long", "max_symbols", "leverage_cap", "live_confirm", "long_program",
                  "kernel_boot_id",
                  "trade_notional_by_symbol", "expected_leverage_max", "expected_margin_mode",  # 第二阶段 §2.1：追加 4 个
                  "expected_multi_assets")
_BOOT_CHANGED_PROBLEM = "引擎重启了，等监视处理"
_BOOT_GUARD_FAILED_PROBLEM = "检查引擎启动编号时出错，开仓闸对引擎按已停止写出"


class BridgeWriter:
    """重写 settings.json 和 watchlist.json：每 10 秒一次（作业 ``bridge_write``），模型状态、相关配置、名单有变化时立刻一次。"""

    def __init__(self, *, layout: BridgeLayout, clock: Clock, bus: EventBus, ledger: Ledger, notifier: Notifier,
                 modelstate: ModelStateService, config_get: Callable[[str], Any], watchlist: WatchlistSource,
                 kernel_boot_id: str) -> None:
        self._layout = layout
        self._clock = clock
        self._bus = bus
        self._ledger = ledger
        self._notifier = notifier
        self._modelstate = modelstate
        self._config_get = config_get
        self._watchlist = watchlist      # 名单判定的唯一出口：每次写之前调它的 observe()
        self._kernel_boot_id = kernel_boot_id
        # 装配层造好监视之后填：EngineWatch.boot_changed。None 时不做这项检查
        self.boot_guard: Callable[[], Awaitable[bool]] | None = None

        self._lock = asyncio.Lock()      # 所有写入排队串行
        self._calls = 0                  # write_now 被调用的次数
        self._covered = 0                # 最近一次写入在读状态之前看到的 _calls 值
        self._last_result = False
        self._version = 0                # 最近一次落盘的版本号；start() 时接着旧文件的号
        self._last_values: BridgeValues | None = None     # 最近一次落盘的 11 项值
        self._last_good: BridgeValues | None = None       # 最近一次「没有不合格项并且文件写成了」的那组值
        self._alerted = False            # 发过「取值不合格」或「写失败」的告警，还没发恢复
        self._subscriptions: list[Subscription] = []
        self._tasks: set[asyncio.Task] = set()
        self._status: dict[str, Any] = {
            "settings_written_ms": None, "settings_version": None, "settings_written": False, "settings_ok": False,
            "settings_problem": "还没有写过设置文件",
            "watchlist_written_ms": None, "watchlist_written": False,
            "watchlist_valid": None, "watchlist_reason": None, "watchlist_members": None,
        }

    # ------------------------------------------------------------ 生命周期

    async def start(self) -> None:
        """读旧 settings.json 里的版本号作为起点；订阅事件；立刻写第一遍。"""
        previous = await asyncio.to_thread(_read_json, self._layout.settings)
        version = previous.get("settings_version") if isinstance(previous, dict) else None
        self._version = version if _is_int(version) else 0
        if not self._subscriptions:
            self._subscriptions = [
                self._bus.subscribe(ModelStateChanged, self._on_event, name="bridge-writer-modelstate"),
                self._bus.subscribe(ConfigChanged, self._on_event, name="bridge-writer-config"),
                self._bus.subscribe(ListSnapshotUpdated, self._on_event, name="bridge-writer-list"),
            ]
        await self.write_now()

    async def stop(self) -> None:
        """退订；等在途的一次写入结束。"""
        subscriptions, self._subscriptions = self._subscriptions, []
        for subscription in subscriptions:
            subscription.cancel()
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
        async with self._lock:
            pass

    def _on_event(self, event: Event) -> None:
        """事件处理函数：起一个任务去写，不在总线的处理协程里等落盘。"""
        if isinstance(event, ConfigChanged) and event.key not in CONFIG_KEYS:
            return
        task = asyncio.get_running_loop().create_task(self.write_now(), name="bridge-write")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ------------------------------------------------------------ 写

    async def write_now(self) -> bool:
        """两个文件各写一遍；返回 settings.json 是否落盘。不抛异常。

        返回的时候，文件内容不早于调用那一刻的模型状态和配置：排队期间来的多个触发可以合并，但合并到的那一次写入
        必须是在它们全部到达之后才开始读状态的；正在写的那一次不算。"""
        self._calls += 1
        mine = self._calls
        async with self._lock:
            if self._covered >= mine:        # 我调用之后才开始读状态的那次写入已经做完：它的内容不早于我
                return self._last_result
            previous = self._covered
            self._covered = self._calls      # 先记，再读状态
            try:
                self._last_result = await self._write_both()
            except BaseException:            # 被取消（或别的打断）：这一次没写成，不能算替排在后面的调用者写过
                self._covered = previous
                raise
            return self._last_result

    async def tick(self) -> None:
        """作业 ``bridge_write`` 调它。内容没变也写：``written_ms`` 是新的。"""
        await self.write_now()

    @property
    def status(self) -> dict:
        return dict(self._status)

    @property
    def last_values(self) -> BridgeValues | None:
        """最近一次落盘的 11 项值，也就是引擎实际拿到的设置；从没写成过是 None。"""
        return self._last_values

    async def _write_both(self) -> bool:
        try:
            content, _view = self._watchlist.observe()      # 名单的判定和作废状态随每一次写入更新
        except Exception:
            log.exception("名单判定出错，这一次按没有名单同步写出")
            content = watchlist_content(None, rules_loaded=False, now_ms=self._clock.now_ms())
        try:
            wrote = await self._write_settings()
        except Exception:
            log.exception("写 settings.json 时出现意外错误")
            self._status.update(settings_written=False, settings_ok=False, settings_problem="写设置文件时出现内部错误")
            wrote = False
        try:
            await self._write_watchlist(content)
        except Exception:
            log.exception("写 watchlist.json 时出现意外错误")
            self._status["watchlist_written"] = False
        return wrote

    async def _write_settings(self) -> bool:
        values, problems = engine_values(snapshot=self._modelstate.current(), config_get=self._config_get,
                                         kernel_boot_id=self._kernel_boot_id, last_good=self._last_good)
        # 检查一：引擎的启动编号变了而监视还没处理 → 这一次的闸强制写成已停止
        forced, guard_failed = False, False
        if self.boot_guard is not None:
            try:
                forced = bool(await self.boot_guard())
            except Exception:                # 查不了就按「变了」处理：这一次写已停止，不放行新开仓
                log.exception("检查引擎启动编号时出错，这一次的闸按已停止写出")
                forced = guard_failed = True
        if forced:
            values = replace(values, gate="stopped")
        # 检查二：别的程序也在往这个桥接目录写设置
        previous_written_ms = self._status["settings_written_ms"]
        if previous_written_ms is not None:
            existing = await asyncio.to_thread(_read_json, self._layout.settings)
            if isinstance(existing, dict):
                other, other_ms = existing.get("kernel_boot_id"), existing.get("written_ms")
                if other != self._kernel_boot_id and _is_int(other_ms) and other_ms > previous_written_ms:
                    self._alert(AlertLevel.CRITICAL, "bridge_foreign_writer",
                                "另一个程序（多半是替身内核 control_stub）正在往这个桥接目录写设置，先把它停掉",
                                dedupe_key="bridge_foreign_writer")

        bumped = values != self._last_values
        version = self._version + 1 if bumped else self._version
        now = self._clock.now_ms()
        document = dict(zip(_SETTINGS_KEYS, (now, version, *_document_values(values).values())))
        try:
            await asyncio.to_thread(atomic_write_json, self._layout.settings, document)
        except OSError as exc:
            problem = f"设置文件写不进去（{type(exc).__name__}：{self._layout.settings}）"
            self._status.update(settings_written=False, settings_ok=False, settings_problem=problem)
            self._alert(AlertLevel.CRITICAL, "bridge_write_failed",
                        f"{problem}。引擎最迟 60 秒后会因设置过期停止新开仓；下一次写入照常重试",
                        dedupe_key="bridge_write_failed")
            self._alerted = True
            return False

        before, self._last_values, self._version = self._last_values, values, version
        if not problems:
            self._last_good = values
        ok = not problems and not forced
        notes = list(problems) + ([_BOOT_GUARD_FAILED_PROBLEM if guard_failed else _BOOT_CHANGED_PROBLEM] if forced else [])
        self._status.update(settings_written_ms=now, settings_version=version, settings_written=True, settings_ok=ok,
                            settings_problem="；".join(notes) if notes else None)
        if bumped:
            await self._audit(now, version, before, values)
        if guard_failed:                 # 和启动编号变化一样不动 _alerted：之后不发「恢复」
            self._alert(AlertLevel.WARNING, "bridge_boot_guard_failed",
                        "检查引擎启动编号时出错，这一次开仓闸对引擎按已停止写出；一直出现时引擎不会新开仓，请查内核日志",
                        dedupe_key="bridge_boot_guard_failed")
        if problems:
            notional_max = _notional_limit(self._config_get)[0]
            self._alert(AlertLevel.CRITICAL, "bridge_settings_invalid",
                        f"写给引擎的设置有不合格的项：{'；'.join(problems)}。开仓闸对引擎已按已停止写出，不合格的值没有生效。"
                        f"把这一项改回允许的范围即可恢复（单笔金额是 {NOTIONAL_MIN} 到 {notional_max} USDT）",
                        dedupe_key="bridge_settings_invalid")
            self._alerted = True
        elif ok and self._alerted:       # 因启动编号变化被强制已停止的那一次不动 _alerted，所以不算恢复
            self._alert(AlertLevel.INFO, "bridge_write_recovered", "写给引擎的设置恢复正常")
            self._alerted = False
        return True

    async def _write_watchlist(self, content: dict) -> None:
        reason = content.get("reason")
        if isinstance(reason, str) and reason.startswith("member_malformed:"):
            self._alert(AlertLevel.WARNING, "bridge_list_malformed",
                        f"名单里有 {len(content.get('_malformed') or [])} 个成员缺字段或写法不对，整份名单按无效写给引擎",
                        dedupe_key="bridge_list_malformed")
        now = self._clock.now_ms()
        document = {"written_ms": now}
        document.update((key, value) for key, value in content.items() if key != "_malformed")
        try:
            await asyncio.to_thread(atomic_write_json, self._layout.watchlist, document)
        except OSError as exc:
            self._status["watchlist_written"] = False
            self._alert(AlertLevel.CRITICAL, "bridge_write_failed",
                        f"名单文件写不进去（{type(exc).__name__}：{self._layout.watchlist}）。"
                        "引擎最迟 60 秒后会因名单过期停止新开仓；下一次写入照常重试",
                        dedupe_key="bridge_write_failed")
            return
        self._status.update(watchlist_written_ms=now, watchlist_written=True, watchlist_valid=document["valid"],
                            watchlist_reason=document["reason"], watchlist_members=len(document["members"]))

    async def _audit(self, at_ms: int, version: int, before: BridgeValues | None, after: BridgeValues) -> None:
        """设置版本号变了：往内核账本追加一条审计，引擎每轮记下用到的版本号，两边据此对得上。"""
        try:
            await self._ledger.write(repo_audit.append, at_ms=at_ms, operator="system", action="bridge.settings",
                                     target=f"settings_version={version}",
                                     before=_document_values(before) if before is not None else None,
                                     after=_document_values(after))
        except Exception:
            log.exception("设置版本 %s 的审计没有写成", version)

    def _alert(self, level: AlertLevel, kind: str, message: str, *, dedupe_key: str | None = None) -> None:
        try:
            self._notifier.raise_alert(level, kind, message, dedupe_key=dedupe_key)
        except Exception:
            log.exception("桥接写入的告警没有发出：%s", kind)


# ====================================================================== 指令和回执

COMMAND_KINDS = ("close_one", "partial_close", "close_all", "switch_model", "reset_symbol",
                 "clear_open_hold")   # 第二阶段 K-2 第 4 条：暂停表人工解除（只由 routes_engine 写出）
ACK_POLL_S = 1.0          # 每秒看一次回执
ACK_WAIT_S = 60.0         # 等回执的上限
EXPIRY_MARGIN_S = 5.0     # 指令的过期时间比等待上限早这么多

_COMMAND_NAME_RE = re.compile(r"^\d+-(.+)$")     # 引擎从指令文件名里取操作号的规则
_ACK_NAME_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}$")


@dataclass(frozen=True)
class SentCommand:
    command_op_id: str
    path: Path
    created_ms: int
    expires_ms: int
    reused: bool          # 这条指令之前已经写过，这次没有再写


class CommandChannel:
    """往 ``control/commands/`` 写指令文件，从 ``control/acks/`` 读引擎的回执。"""

    def __init__(self, *, layout: BridgeLayout, clock: Clock) -> None:
        self._layout = layout
        self._clock = clock

    async def send(self, *, op_id: str, kind: str, operator: str, wait_s: float, symbol: str | None = None,
                   side: str | None = None, fraction: float | None = None, model: str | None = None) -> SentCommand:
        """写一条指令。同一个操作号已有回执或已有指令文件时不再写（``reused=True``）。写不出文件时抛 ``OSError``。

        ``wait_s`` 是调用方打算等回执的上限，指令的过期时间比它早 ``EXPIRY_MARGIN_S`` 秒。"""
        if kind not in COMMAND_KINDS:
            raise ValueError(f"不认识的指令类型：{kind!r}")
        command = {"op_id": command_op_id(op_id), "kind": kind, "symbol": symbol, "side": side, "fraction": fraction,
                   "model": model, "operator": operator}
        return await asyncio.to_thread(self._send, command, float(wait_s))

    def _send(self, command: dict[str, Any], wait_s: float) -> SentCommand:
        layout = self._layout
        cid = command["op_id"]
        os.makedirs(layout.commands, exist_ok=True)
        # 取号和写文件在同一把锁里做：对 control/ 目录本身加排他锁，和替身内核的做法相同，两边不会撞号
        fd = os.open(layout.control, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            created_ms = self._clock.now_ms()
            expires_ms = created_ms + int(round((wait_s - EXPIRY_MARGIN_S) * 1000))
            existing, seq = self._scan(cid)
            ack_path = layout.acks / f"{cid}.json"
            if existing is not None or os.path.exists(ack_path):
                previous = _read_json(existing) if existing is not None else None
                if isinstance(previous, dict):
                    if _is_int(previous.get("created_ms")):
                        created_ms = previous["created_ms"]
                    if _is_int(previous.get("expires_ms")):
                        expires_ms = previous["expires_ms"]
                return SentCommand(cid, existing if existing is not None else ack_path, created_ms, expires_ms, True)
            path = layout.commands / f"{seq + 1:06d}-{cid}.json"
            atomic_write_json(path, {**command, "created_ms": created_ms, "expires_ms": expires_ms})
            return SentCommand(cid, path, created_ms, expires_ms, False)
        finally:
            os.close(fd)

    def _scan(self, cid: str) -> tuple[Path | None, int]:
        """看 ``commands/`` 和 ``commands/done/``：返回（同号的指令文件或 None, 现有指令文件的最大序号）。

        「同号」照引擎的判法：文件名去掉 ``.json`` 后取出操作号，再做相等比较（操作号允许带 ``-``，不能按结尾匹配）。"""
        found: Path | None = None
        seq = 0
        for directory in (self._layout.commands, self._layout.commands_done):
            try:
                names = os.listdir(directory)
            except OSError:
                continue
            for name in names:
                if name.startswith(".") or not name.endswith(".json"):
                    continue
                stem = name[: -len(".json")]
                head = stem.split("-", 1)[0]
                if head.isdigit():
                    seq = max(seq, int(head))
                match = _COMMAND_NAME_RE.match(stem)
                if found is None and (match.group(1) if match else stem) == cid:
                    found = Path(directory) / name
        return found, seq

    async def pending(self, *, command_op_id: str | None = None, symbol: str | None = None, side: str | None = None,
                      kinds: tuple[str, ...] = ()) -> dict | None:
        """只读：``control/commands/``（不看 ``done/``）里有没有一条还在等引擎处理的指令，即没有回执、也没过 ``expires_ms``。

        给 ``command_op_id`` 按操作号找（同号的判法同 ``_scan``）；不给就按 ``symbol``、``side``、``kinds`` 找同一持仓上这几种
        指令（币种是交易所原始代码、方向小写，就是指令文件里的写法）。有就返回
        ``{"op_id","kind","symbol","side","expires_ms"}``（多条时取文件名最小的），没有返回 None。

        不写任何东西，也不取 ``control/`` 的锁。指令目录还不存在算没有；目录读不了抛 ``OSError``，由调用方决定怎么办。
        引擎会同时把指令归档走：列目录之后不见了的、读不了的、内容不对的文件一律跳过。"""
        return await asyncio.to_thread(self._pending, command_op_id, symbol, side, tuple(kinds))

    def _pending(self, cid: str | None, symbol: str | None, side: str | None, kinds: tuple[str, ...]) -> dict | None:
        layout = self._layout
        try:
            names = sorted(os.listdir(layout.commands))
        except FileNotFoundError:
            return None
        now = self._clock.now_ms()
        for name in names:
            if name.startswith(".") or not name.endswith(".json"):
                continue
            stem = name[: -len(".json")]
            match = _COMMAND_NAME_RE.match(stem)
            found = match.group(1) if match else stem
            if cid is not None and found != cid:
                continue
            command = _read_json(layout.commands / name)
            if not isinstance(command, dict):
                continue
            expires = command.get("expires_ms")
            if not _is_int(expires) or now > expires:   # 和引擎同一个判法：now > expires_ms 才算过期
                continue
            if cid is None and (command.get("kind") not in kinds or command.get("symbol") != symbol
                                or command.get("side") != side):
                continue
            if os.path.exists(layout.acks / f"{found}.json"):   # 回执已经写了，只是还没归档
                continue
            return {"op_id": found, "kind": command.get("kind"), "symbol": command.get("symbol"),
                    "side": command.get("side"), "expires_ms": expires}
        return None

    async def read_ack(self, command_op_id: str) -> dict | None:
        """读这条指令的回执。回执文件不存在、读不了、不是对象 → None。"""
        if not isinstance(command_op_id, str) or not _ACK_NAME_RE.match(command_op_id):
            return None
        ack = await asyncio.to_thread(_read_json, self._layout.acks / f"{command_op_id}.json")
        return ack if isinstance(ack, dict) else None

    async def wait_ack(self, command_op_id: str, *, wait_s: float, poll_s: float = ACK_POLL_S) -> dict | None:
        """每 ``poll_s`` 秒看一次回执，最多等 ``wait_s`` 秒；到时限还没有返回 None。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(float(wait_s), 0.0)
        while True:
            ack = await self.read_ack(command_op_id)
            if ack is not None:
                return ack
            remaining = deadline - loop.time()
            if remaining <= 0:
                return None
            await asyncio.sleep(min(max(float(poll_s), 0.01), remaining))

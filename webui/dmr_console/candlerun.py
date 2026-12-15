"""K 线序列的连续段与新鲜度（v3 热修，遗留 v2-#19）。纯逻辑：不碰 NiceGUI、不碰网络；任何输入都不抛异常。

为什么需要：内核 ``GET /candles`` 先取账本里最新的 ``limit`` 根，**不足 ``limit`` 根**才向交易所补最新的一段（一次要 99 根，
其中最新一根还没收盘；补到的不落盘）。账本只给监控中的合约写新 K 线，每个（合约, 周期）最多留 500 根。于是内核不监控的合约，
账本里留着 200 根以上的旧 K 线时，页面要 200 根拿到的就是旧的，中间还可能缺一段。

控制台的办法（只改控制台，不改内核）：序列停在过去或中间有洞时，再向同一个接口要一次 ``limit=MORE_LIMIT``（比内核存的多，
内核就会去补），然后只留**最新的连续一段**。本模块给出这里用到的全部判断：

- 连续的一段（``trailing_run``、``contiguous``）：从最新一根往回走，相邻两根正好差一个周期就继续，遇到第一个洞停下。
  接在洞后面的一段，内核给它前 n 根算的 DMR 用到了洞之前的 K 线（内核的 DMR 是「中价 ÷ 前一根中价」的 n 期均值，第 i 个值
  用到第 i−n 到第 i 根），置空；成交与止损段照内核自己的规则按所示首根裁剪（平仓早于首根的成交、结束早于首根的止损段不要）。
- 该补了（``newer_due``）：最新一根的下一根已经收盘 ``DUE_GRACE_MS`` 以上。监控中的合约，内核在收盘后 ``kline_delay_s``
  （默认 3、最大 60 秒）才取数，所以健康的序列永远不会被判成该补了。
- 落后（``behind``）：同上，但宽限是 ``BEHIND_GRACE_MS``。页面据此提示「之后没有取到新的 K 线」；比「该补了」多出来的时间
  留给控制台先补一次、失败后再试一次。
- 要不要加大（``wants_more``）与请求预算（``Supplement``、``SupplementBook``）：健康的序列一次都不发；需要的序列每收盘
  一根 K 线一次；没补到就退避重试（60 秒起翻倍，最长 ``RETRY_CAP_MS``）；同一（合约, 周期）两次之间至少 ``RETRY_MS``。
  发之前先占位（``reserve``），请求被取消或处理出错也不会重发；还在等待的、手上还是最新的台账条目不会因为容量被丢掉。
- 没补上的回答（``Supplement.took``）：内核自己向交易所取数失败时 ``GET /candles`` 照样回 200，只给账本里的。加大请求的
  回答里最新的连续一段接在洞后面、又不到 ``KERNEL_FETCH_BARS`` 根，就是这种回答：算没补到（退避重试），也不拿它换掉手上
  更长的一段——只要它还接得上手上那一段（首根不晚于手上最新一根的下一根）；接不上就换上（交易所自己缺了一根时就是这样）。
- 画哪一份（``compose``）：基础请求的连续段与台账里的连续段，谁更新用谁；基础请求的连续段正好接在台账那一段后面时两段
  接起来（新的一根到了、加大请求还没到或没成功时，图表不缩成洞后面的那几根）；成交与止损段始终取基础请求的（每次轮询都是新的）。
- 要不要说一声（``gap_note``）：所示的不足要的根数、而内核的回答里还有更早的没画出来（隔着缺口），或者没补到。

时间一律是毫秒；「现在」由调用方传入（控制器用注入的时钟）。

引擎模式（P4）：``contiguous``、``newer_due``、``behind``、``wants_more``、``compose`` 多一个可选参数 ``periods``（周期 → 毫秒，
缺省 ``PERIOD_MS``），``contiguous``、``compose`` 另有 ``dmr_window``（缺省 ``DMR_WINDOW``）。引擎模式的调用方传
``engineviews.ENGINE_PERIOD_MS`` 和 ``None``：``dmr`` 是引擎每轮记下的原值，不做「接在洞后面的前 n 根置空」那套推断。
不传时与原来逐字节相同；``PERIOD_MS``、``DMR_WINDOW`` 两张表本身不动。
"""
from __future__ import annotations

import asyncio
import math
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from dmr_console import riskviews as R

# 与内核 /candles 相同的数（dmr_kernel/api/routes_read.py；测试核对内核源码里仍是这些数）
PERIOD_MS = {"15m": 900_000, "1h": 3_600_000}
DMR_WINDOW = {"15m": 12, "1h": 6}  # 周期 → DMR 的 n
DEFAULT_LIMIT = 200  # 不带 limit 时内核给的根数
MORE_LIMIT = 1000  # limit 的上限；内核每个（合约, 周期）最多存 500 根，要 1000 根它一定会去补
KERNEL_FETCH_BARS = 98  # 内核一次向交易所要 99 根，最新一根还没收盘：最多补出 98 根连续的

DUE_GRACE_MS = 90_000  # 下一根收盘这么久之后还没有它：该补了
BEHIND_GRACE_MS = 180_000  # 下一根收盘这么久之后还没有它：落后，页面要说出来
RETRY_MS = 60_000  # 同一（合约, 周期）两次加大请求的最小间隔，也是没补到之后的第一次退避
RETRY_CAP_MS = 300_000  # 连续没补到时退避的上限：内核恢复之后最多再等这么久（15m 与 1h 相同）
REVOKED_HOLD_MS = 5_000  # 加大请求得到 401（令牌失效）不算没补到，但这个（合约, 周期）至少隔这么久才让别的会话再发
BOOK_CAPACITY = 256  # 台账记这么多个（合约, 周期）；还在等待的、手上还是最新的条目不丢，所以可能暂时多出一些
BOOK_HARD_CAP = 1024  # 台账的硬上限：超出就从最久没用的丢起，还在等待的也丢

GAP = "gap"  # gap_note：更早的 K 线与所示这一段之间有缺口，没有画出
GAP_RETRY = "retry"  # gap_note：同上，而且所示这一段很短、最近一次加大请求没补到（之后还会再试）


# ------------------------------------------------------------------ 取值帮手

def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _list(data: Any, key: str) -> list:
    value = data.get(key) if isinstance(data, Mapping) else None
    return value if isinstance(value, list) else []


def _bar_time(item: Any) -> int | None:
    """这一根的开盘时间；图表画不出来的条目（不是五项以上、时间不是整数、开高低收有解析不了或不是有限数的）给 None。"""
    if not isinstance(item, (list, tuple)) or len(item) < 5:
        return None
    for value in item[1:5]:
        if isinstance(value, float):  # 内核给的就是浮点数：有限即可，不必绕道 Decimal（每次轮询都要过一遍）
            if not math.isfinite(value):
                return None
            continue
        number = R.dec(value)
        if number is None or not math.isfinite(float(number)):
            return None
    return _int(item[0])


def open_times(data: Any) -> list[int]:
    """有效 K 线的开盘时间：升序、不重复。"""
    return sorted({stamp for stamp in map(_bar_time, _list(data, "candles")) if stamp is not None})


def last_open(data: Any) -> int | None:
    """最新一根有效 K 线的开盘时间；没有就是 None。"""
    times = open_times(data)
    return times[-1] if times else None


# ------------------------------------------------------------------ 连续段

def trailing_run(times: Sequence[int], period_ms: int) -> list[int]:
    """升序、不重复的开盘时间里最新的连续一段（相邻两根正好差一个周期）。"""
    if not times:
        return []
    start = len(times) - 1
    while start > 0 and times[start] - times[start - 1] == period_ms:
        start -= 1
    return list(times[start:])


def _not_before(items: Any, end_key: str, first_ms: int) -> list:
    """成交（``close_ms``）或止损段（``to_ms``）里结束时间不早于 ``first_ms`` 的；结束时间不是整数的（未结束、坏数据）原样保留。"""
    out = []
    for item in items if isinstance(items, list) else []:
        end = _int(item.get(end_key)) if isinstance(item, Mapping) else None
        if end is None or end >= first_ms:
            out.append(item)
    return out


def contiguous(data: Any, tf: Any, limit: int | None = None, *, periods: Mapping[str, int] = PERIOD_MS,
               dmr_window: Mapping[str, int] | None = DMR_WINDOW) -> Any:
    """只留最新的连续一段（给了 ``limit`` 就再留其中最新的 ``limit`` 根）；DMR、成交、止损段跟着裁（见模块说明）。

    没有要裁的（本来就连续、也没超出根数）、周期不认识、数据不是字典时返回原对象；否则返回新字典，不改入参。"""
    period = periods.get(tf) if isinstance(tf, str) else None
    if period is None or not isinstance(data, Mapping):
        return data
    times = open_times(data)
    run = trailing_run(times, period)
    shown = run[-limit:] if _int(limit) is not None and limit > 0 else run
    if len(shown) == len(times):
        return data
    keep = set(shown)
    window = dmr_window.get(tf, 0) if dmr_window is not None else 0  # None：引擎模式，DMR 是原值，不推断
    tainted = set(run[:window]) if len(run) < len(times) else set()  # 接在洞后面：前 n 根的 DMR 用到了洞之前的 K 线
    dmr = [[item[0], None] if item[0] in tainted else item for item in _list(data, "dmr")
           if isinstance(item, (list, tuple)) and len(item) >= 2 and _int(item[0]) in keep]
    return {**data, "candles": [item for item in _list(data, "candles") if _bar_time(item) in keep], "dmr": dmr,
            "trades": _not_before(data.get("trades"), "close_ms", shown[0]),
            "stops": _not_before(data.get("stops"), "to_ms", shown[0])}


# ------------------------------------------------------------------ 新鲜度

def _overdue(last_ms: Any, tf: Any, now_ms: int, grace_ms: int, periods: Mapping[str, int] = PERIOD_MS) -> bool:
    period = periods.get(tf) if isinstance(tf, str) else None
    stamp = _int(last_ms)
    return period is not None and stamp is not None and now_ms >= stamp + 2 * period + grace_ms


def newer_due(last_ms: Any, tf: Any, now_ms: int, *, periods: Mapping[str, int] = PERIOD_MS) -> bool:
    """最新一根开盘于 ``last_ms``：它的下一根已经收盘 ``DUE_GRACE_MS`` 以上，该有更新的一根了。判断不了（没有 K 线、周期不认识）算否。"""
    return _overdue(last_ms, tf, now_ms, DUE_GRACE_MS, periods)


def behind(last_ms: Any, tf: Any, now_ms: int, *, periods: Mapping[str, int] = PERIOD_MS) -> bool:
    """同 ``newer_due``，宽限是 ``BEHIND_GRACE_MS``：到这时还没有更新的一根，页面要如实提示。"""
    return _overdue(last_ms, tf, now_ms, BEHIND_GRACE_MS, periods)


def wants_more(data: Any, tf: Any, limit: int, now_ms: int, *, periods: Mapping[str, int] = PERIOD_MS) -> bool:
    """基础请求（要 ``limit`` 根）的回答值不值得再要一次加大的。三条都满足才要：

    1. 回来的根数不少于 ``limit``——不足说明内核这一次已经自己向交易所补过，再要也是同样的结果；
    2. ``limit`` 小于 ``MORE_LIMIT``——否则没法再加大；
    3. 最新的连续一段该补了，或者它前面有洞而且不到 ``KERNEL_FETCH_BARS`` 根（已有这么多时再要也不会更长）。"""
    period = periods.get(tf) if isinstance(tf, str) else None
    if period is None or limit >= MORE_LIMIT or len(_list(data, "candles")) < limit:
        return False
    times = open_times(data)
    run = trailing_run(times, period)
    if not run:
        return False
    return newer_due(run[-1], tf, now_ms, periods=periods) or (len(run) < len(times) and len(run) < KERNEL_FETCH_BARS)


# ------------------------------------------------------------------ 画哪一份

def _dmr_time(item: Any) -> int | None:
    return _int(item[0]) if isinstance(item, (list, tuple)) and len(item) >= 2 else None


def compose(base: Any, extra: Any, tf: Any, limit: Any, *, periods: Mapping[str, int] = PERIOD_MS,
            dmr_window: Mapping[str, int] | None = DMR_WINDOW) -> Any:
    """页面用的 K 线数据。``base`` 是本次基础请求的回答，``extra`` 是台账里加大请求得到的连续段（没有就是 None）。

    K 线与 DMR：两者各取最新的连续一段。

    - ``base`` 的那一段比 ``extra`` 的短、比它新、而且正好接在它后面（``extra`` 最新一根的下一根就在 ``base`` 的那一段里）：
      两段接起来——``extra`` 的照用，后面接上 ``base`` 里更新的几根（它们的 DMR 取 ``base`` 的；``base`` 那一段接在洞后面时
      前 n 根已被 ``contiguous`` 置空），根数与 ``extra`` 那一段相同（窗口往前滑，与下一次加大请求成功后会得到的一样）。
      新的一根到了、加大请求还没到或没成功时，图表不缩成洞后面的那几根。
    - 否则谁的最新一根更新用谁，一样新用更长的，再一样用 ``base``。

    成交与止损段：始终取 ``base`` 的（每次轮询都是新的），按所示首根裁剪。用 ``base`` 且没有要裁的时返回 ``base`` 原对象。"""
    view = contiguous(base, tf, limit, periods=periods, dmr_window=dmr_window)
    period = periods.get(tf) if isinstance(tf, str) else None
    other = contiguous(extra, tf, periods=periods, dmr_window=dmr_window) if extra is not None and period is not None else None
    held = open_times(other)
    if not held:
        return view
    mine = open_times(view)
    cap = limit if _int(limit) is not None and limit > 0 else len(held) + len(mine)
    cap = min(cap, len(held))
    if mine and len(mine) < cap and held[-1] + period in mine:
        newer = [stamp for stamp in mine if stamp > held[-1]]  # 接上
    elif not mine or (held[-1], cap) > (mine[-1], len(mine)):
        newer = []
    else:
        return view
    keep, added = set((held + newer)[-cap:]), set(newer)
    source = base if isinstance(base, Mapping) else {}
    first = min(keep)
    return {**source,
            "candles": [item for item in _list(other, "candles") if _bar_time(item) in keep]
            + [item for item in _list(view, "candles") if _bar_time(item) in added],
            "dmr": [item for item in _list(other, "dmr") if _dmr_time(item) in keep]
            + [item for item in _list(view, "dmr") if _dmr_time(item) in added],
            "trades": _not_before(source.get("trades"), "close_ms", first),
            "stops": _not_before(source.get("stops"), "to_ms", first)}


def gap_note(base: Any, view: Any, limit: Any, *, failed: bool = False) -> str | None:
    """所示这一段（``view``）要不要向操作员说明为什么不足 ``limit`` 根。``base`` 是本次基础请求的回答。

    - 所示的不足 ``limit`` 根，而 ``base`` 里还有比它首根更早的 K 线：它们与所示这一段之间有缺口，没有画出 → ``GAP``；
      这一段还不到 ``KERNEL_FETCH_BARS`` 根（加大请求本可以补到这么多）而最近一次加大请求没补到（``failed``）→ ``GAP_RETRY``。
    - 其余（没有 K 线、够数、内核本来就只有这些）→ None。"""
    shown, times = open_times(view), open_times(base)
    if not shown or not times or times[0] >= shown[0] or (_int(limit) is not None and len(shown) >= limit):
        return None
    return GAP_RETRY if failed and len(shown) < KERNEL_FETCH_BARS else GAP


# ------------------------------------------------------------------ 加大请求的台账

@dataclass
class Supplement:
    """一个（合约, 周期）的加大请求台账。``lock``：同一时刻只让一个会话去要，其余的等它做完用它的结果。"""

    tf: str
    data: dict | None = None  # 最近一次加大请求得到的连续段（只有 candles 与 dmr，最多 DEFAULT_LIMIT 根；成交与止损段不存，见 compose）
    last_ms: int | None = None  # 它最新一根的开盘时间
    not_before_ms: int = 0  # 在此之前不再发加大请求
    failures: int = 0  # 连续没补到的次数
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)

    def should_ask(self, base_last_ms: int | None, now_ms: int) -> bool:
        """现在该不该发加大请求：过了 ``not_before_ms``，并且手上还没有结果、或手上的结果该补了、或最近一次没补到、
        或基础请求里（最新一根开盘于 ``base_last_ms``）出现了比它更新的 K 线。"""
        if self.waiting(now_ms):
            return False
        return self.failures > 0 or not self.current(now_ms) or (base_last_ms is not None and base_last_ms > self.last_ms)

    def waiting(self, now_ms: int) -> bool:
        """还没到 ``not_before_ms``。它比最长的退避还远（本机时钟往前跳过又回来了）时不可能是正常记下的：当它已经到期。"""
        return now_ms < self.not_before_ms <= now_ms + RETRY_CAP_MS

    def current(self, now_ms: int) -> bool:
        """手上有结果，而且还不到该补的时候。"""
        return self.data is not None and self.last_ms is not None and not newer_due(self.last_ms, self.tf, now_ms)

    def reserve(self, now_ms: int) -> None:
        """马上要发加大请求了：先把下一次推到 ``RETRY_MS`` 之后。这样请求被取消（页面关了）、处理结果时出错，都不会在下一次
        轮询重发；正常回来后由 ``took`` / ``failed`` 改成该有的等待。"""
        self.not_before_ms = now_ms + RETRY_MS

    def took(self, data: Any, now_ms: int) -> None:
        """加大请求回来了。比手上的新（或一样新）就换上，只存最新的 ``DEFAULT_LIMIT`` 根（``compose`` 用不到更多）；
        回来的仍然该补了（内核补不了）算没补到。

        回来的这一段接在洞后面、又不到 ``KERNEL_FETCH_BARS`` 根：内核这一次没有补上（它自己向交易所取数失败时照样回 200，
        只给账本里的）。也算没补到；手上那一段比它长、它又还接得上手上那一段（首根不晚于手上最新一根的下一根）就不换
        （新的一根由 ``compose`` 接在手上那一段后面），手上还没有或不比它长才留下它。接不上的（首根比手上最新一根的下一根
        还晚：交易所自己缺了一根，回答是那一根之后的几根）照样换上——留着手上的，图表会一直停在缺的那一根之前——仍算没补到。
        完整的回答（前面没有洞，或已有 ``KERNEL_FETCH_BARS`` 根）照常换上，包括洞滑出内核补数范围后变短的那一次。"""
        kept = contiguous(data, self.tf, DEFAULT_LIMIT)
        run = open_times(kept)
        last = run[-1] if run else None
        unfilled = 0 < len(run) < KERNEL_FETCH_BARS and len(run) < len(open_times(data))
        held = (unfilled and self.last_ms is not None and len(run) < len(_list(self.data, "candles"))
                and run[0] <= self.last_ms + PERIOD_MS.get(self.tf, 0))  # 没补上、手上的更长、还接得上：手上的留着
        if last is not None and (self.last_ms is None or last >= self.last_ms) and not held:
            self.data = {"candles": list(_list(kept, "candles")), "dmr": list(_list(kept, "dmr"))}
            self.last_ms = last
        self._attempted(now_ms, ok=last is not None and not unfilled and not newer_due(last, self.tf, now_ms))

    def failed(self, now_ms: int) -> None:
        """加大请求出错（内核回错误、超时、连不上）。"""
        self._attempted(now_ms, ok=False)

    def _attempted(self, now_ms: int, *, ok: bool) -> None:
        self.failures = 0 if ok else self.failures + 1
        wait = RETRY_MS if ok else min(RETRY_MS * 2 ** min(self.failures - 1, 8), RETRY_CAP_MS)
        self.not_before_ms = now_ms + wait


class SupplementBook:
    """各（合约, 周期）的台账。一个控制台进程一份，所有浏览器会话共用，预算才是按合约而不是按会话算的。"""

    def __init__(self, capacity: int = BOOK_CAPACITY, hard_cap: int = BOOK_HARD_CAP) -> None:
        self.capacity = max(1, capacity)
        self.hard_cap = max(self.capacity, hard_cap)
        self._entries: OrderedDict[tuple[str, str], Supplement] = OrderedDict()

    def __len__(self) -> int:
        return len(self._entries)

    def entry(self, symbol: Any, tf: str, now_ms: int) -> Supplement:
        """取（没有就新建）这个合约、这个周期的台账。新建后超出容量时从最久没用的丢起，但**还在等待的不丢**（``not_before_ms``
        还没到，或请求正在途中），**手上还是最新的也不丢**（还不到该补的时候）：丢了就忘了等待、忘了这一根已经要过，回来看时
        又会发加大请求。所以轮换着看的合约多于容量时台账会暂时多出一些，等它们的等待到期、手上的该补了、再有新条目时才丢。
        无论如何不超过硬上限 ``hard_cap``：超出就从最久没用的丢起，还在等待的也丢。合约代码按内核的写法归一（去空白、转大写）。"""
        key = (str(symbol).strip().upper(), tf)
        found = self._entries.get(key)
        if found is None:
            found = self._entries[key] = Supplement(tf)
            spare = [k for k, e in self._entries.items()
                     if k != key and not e.waiting(now_ms) and not e.lock.locked() and not e.current(now_ms)]
            for old in spare[:max(0, len(self._entries) - self.capacity)]:
                del self._entries[old]
            while len(self._entries) > self.hard_cap:
                self._entries.popitem(last=False)
        self._entries.move_to_end(key)
        return found

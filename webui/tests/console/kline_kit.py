"""K 线连续段与补数测试的公共夹具（只给 tests/console 用）。

``KernelModel``：按内核 ``GET /candles`` 的读法造响应的假内核（测试自备，不导入内核）。读法照
``dmr_kernel/api/routes_read.py::_closed_bars``：先取账本里最新的 ``limit`` 根；**不足 ``limit`` 根**才向交易所要最新的一段
（99 根里最新一根还没收盘，所以是 98 根）并进来，已有的那根以账本为准；补到的不落盘。DMR 对回来的整段算，前 n−1 个为 null；
成交与止损段按「首根 K 线之后」给。它同时记下每次请求的时刻与参数，供用例数请求。
"""
from __future__ import annotations

from typing import Any

from console_kit import START_MS, ManualClock

STEP = 900_000  # 15m
HOUR = 3_600_000
PERIODS = {"15m": STEP, "1h": HOUR}
WINDOWS = {"15m": 12, "1h": 6}  # 内核 DMR 的 n
FETCHED = 98  # 内核一次能从交易所补到的已收盘 K 线根数
MORE = 1000  # 控制台加大请求用的 limit


def span(first: int, count: int, step: int = STEP) -> list[int]:
    return [first + i * step for i in range(count)]


def newest_closed(now_ms: int, step: int = STEP) -> int:
    """此刻最新一根已收盘 K 线的开盘时间。"""
    return now_ms // step * step - step


def bar(open_ms: int, step: int = STEP) -> list[Any]:
    price = 100 + (open_ms // step) % 40
    return [open_ms, float(price), float(price + 5), float(price - 5), float(price + 2), 10.0]


def response(times: Any, *, tf: str = "15m", trades: Any = (), stops: Any = ()) -> dict:
    """内核对这几根 K 线的回答。DMR 的值取「这一根在本次回答里的序号」，便于核对哪些值被置空、哪些原样保留。"""
    times = sorted(times)
    if not times:
        return {"candles": [], "dmr": [], "trades": [], "stops": []}
    first, step, n = times[0], PERIODS[tf], WINDOWS[tf]
    return {
        "candles": [bar(t, step) for t in times],
        "dmr": [[t, None if i < n - 1 else float(i)] for i, t in enumerate(times)],
        "trades": [dict(t) for t in trades if t["close_ms"] >= first],
        "stops": [dict(s) for s in stops if s["to_ms"] is None or s["to_ms"] >= first],
    }


def opens(data: Any) -> list[int]:
    return [item[0] for item in data["candles"]]


def is_contiguous(times: list[int], step: int = STEP) -> bool:
    return all(b - a == step for a, b in zip(times, times[1:]))


class KernelModel:
    """可放进 ``FakeKernelClient.set("candles", …)`` 的假内核。

    - ``ledger``：账本里这个合约已有的 K 线（开盘时间）。
    - ``monitored``：内核在监控它——每根 K 线收盘 ``delay_ms`` 后写进账本（只留最新 500 根）。
    - ``exchange``：交易所此刻给不给得出 K 线（False = 出错或对时失败，内核补不了）。
    - ``exchange_lacks``：交易所自己的数据里缺的 K 线（开盘时间）：内核取数成功，只是要到的里面没有这几根。
    - ``fail_more``：加大请求（limit 大于 ``plain_limit``）时抛出的异常。
    """

    def __init__(self, clock: ManualClock, *, ledger: Any = (), tf: str = "15m", monitored: bool = False, exchange: bool = True,
                 delay_ms: int = 3_000, plain_limit: int = 200) -> None:
        self.clock = clock
        self.tf = tf
        self.step = PERIODS[tf]
        self.ledger: set[int] = set(ledger)
        self.monitored = monitored
        self.exchange = exchange
        self.exchange_lacks: set[int] = set()
        self.delay_ms = delay_ms
        self.plain_limit = plain_limit
        self.fail_more: BaseException | None = None
        self.trades: list[dict] = []
        self.stops: list[dict] = []
        self.requests: list[tuple[int, dict]] = []

    # --- 内核一侧
    def exchange_bars(self) -> list[int]:
        newest = newest_closed(self.clock.now_ms(), self.step)
        return [t for t in span(newest - (FETCHED - 1) * self.step, FETCHED, self.step) if t not in self.exchange_lacks]

    def _keep_up(self) -> None:
        if not self.monitored or not self.ledger:
            return
        newest = newest_closed(self.clock.now_ms() - self.delay_ms, self.step)
        self.ledger.update(range(max(self.ledger) + self.step, newest + self.step, self.step))
        self.ledger = set(sorted(self.ledger)[-500:])

    def bars(self, limit: int) -> list[int]:
        self._keep_up()
        rows = sorted(self.ledger)[-limit:]
        if len(rows) < limit and self.exchange:
            rows = sorted(set(rows) | set(self.exchange_bars()))[-limit:]
        return rows

    def __call__(self, _token: str, **query: Any) -> dict:
        self.requests.append((self.clock.now_ms(), dict(query)))
        limit = query.get("limit", 200)
        if limit > self.plain_limit and self.fail_more is not None:
            raise self.fail_more
        return response(self.bars(limit), tf=self.tf, trades=self.trades, stops=self.stops)

    # --- 用例一侧
    def more(self) -> list[int]:
        """各次加大请求的时刻（毫秒）。"""
        return [at for at, query in self.requests if query.get("limit", 200) > self.plain_limit]

    def plain(self) -> list[int]:
        return [at for at, query in self.requests if query.get("limit", 200) <= self.plain_limit]


def stale_ledger(now_ms: int = START_MS, *, step: int = STEP, days_old: int = 4, count: int = 300, hole_at: int = 120) -> list[int]:
    """生产上见到的样子：账本里有 ``count`` 根旧 K 线，最新一根在 ``days_old`` 天前，中间还缺一段（``hole_at`` 根之后缺 300 根）。"""
    last = newest_closed(now_ms, step) - days_old * 86_400_000
    newer = span(last - (count - hole_at - 1) * step, count - hole_at, step)
    older = span(newer[0] - (300 + hole_at) * step, hole_at, step)
    return older + newer

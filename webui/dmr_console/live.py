"""每个浏览器会话一个的「实时数据」控制器：拉取内核的只读接口、判定连通、保留失联前的数据、给页面提供视图。

规则（报告 4.10、设计约定第 11 节）：

- 任何一次传输层失败（连不上、超时、响应无法解析）就算与内核失联：状态条出现失联横幅、全部按钮禁用；
  **失联前的数据继续保留并标注「失联前」**，不清空、不假装还是最新的。第一次成功立刻恢复。
- 内核回了错误（含 503 暂时读不到）说明内核活着：链路正常，该部分的错误记在 ``errors`` 里；会话令牌失效（401）
  标记 ``session_invalid``，由页面送回登录页，之后不再拿死令牌敲内核。
- 同一批次里只要有一个部分传输失败，整个链路就判失联（宁可误判，不漏判），成功的部分照常入库。
- 版本号：每个部分的数据**真的变了**才加一，页面据此决定要不要重画表格；链路在失联/恢复时变一次。
- 事件流只是刷新提示：收到帧只重新拉对应的部分；每次（重）连上都全量刷新一次。事件流在有页面在线时才运行。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterable
from datetime import tzinfo
from typing import Any

from dmr_console import candlerun as K
from dmr_console import engineviews as EV
from dmr_console.actions import Actions
from dmr_console.client import KernelApi, KernelError, KernelUnreachable
from dmr_console.clock import Clock
from dmr_console.events import PARTS, refresh_parts_for_frame
from dmr_console.i18n import DEFAULT_LOCALE, locale_scope, tr
from dmr_console.link import LinkMonitor
from dmr_console.session import ConsoleSession
from dmr_console.state import ButtonState, StatusBar, build_status_bar, button_states
from dmr_console.views import (OPLOG_CAP, PositionGroup, alert_rows, group_positions, merge_oplog, oplog_rows, rejected_rows,
                               watchlist_rows, watchlist_summary)

log = logging.getLogger(__name__)

DEFAULT_OPLOG_PAGE = 100
DEFAULT_ALERTS_LIMIT = 50
DEFAULT_STREAM_GRACE_S = 10.0  # 换页时旧页面先走、新页面随后到：宽限期内不重启事件流

_ATTRS = {"state": "state", "positions": "positions", "external": "external", "alerts": "alerts", "watchlist": "watchlist",
           "trades": "trades", "stats": "stats", "candles": "candles", "stats_trades": "stats_trades"}
STATS_GROUPS = ("model", "ownership", "side", "symbol")  # 统计页的四张分组表，各向内核要一次
# 统计页收益分析（v3）用的逐笔：按平仓时间新的在前，一次取到内核的单次上限（GET /trades 的 limit 最大 1000）
STATS_TRADES_LIMIT = 1000
# 引擎模式（P4）页面专属的部分：多币种任务页的列表与单币详情、订单成交页的订单与成交。和名单一样只有对应页面在线时才拉
ENGINE_PARTS = ("engine_symbols", "engine_symbol", "orders", "engine_fills")
_ATTRS.update({part: part for part in ENGINE_PARTS})
ENGINE_FILLS_LIMIT = 200
ENGINE_SYMBOL_CYCLES = 20
# 第二阶段（C-6，§10 R-20 ②）：统计页的权益曲线是页面专属的部分（规则照 engine_fills：只有统计页在线时才拉），最近 7 天、500 点
ACCOUNT_HISTORY_PART = "account_history"
ACCOUNT_HISTORY_WINDOW_MS = 7 * 24 * 3_600_000
ACCOUNT_HISTORY_POINTS = 500
_ATTRS[ACCOUNT_HISTORY_PART] = ACCOUNT_HISTORY_PART


def _item_id(item: Any) -> int | None:
    value = item.get("id") if isinstance(item, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


class LiveController:
    def __init__(self, api: KernelApi, session: ConsoleSession, clock: Clock, *, tz: tzinfo | None = None,
                 oplog_page: int = DEFAULT_OPLOG_PAGE, alerts_limit: int = DEFAULT_ALERTS_LIMIT,
                 stream_factory: Callable[["LiveController"], Any] | None = None,
                 stream_grace_s: float = DEFAULT_STREAM_GRACE_S, env_hint: str | None = None,
                 operations_enabled: bool = False, locale_provider: Callable[[], str] | None = None,
                 supplements: K.SupplementBook | None = None) -> None:
        self.api = api
        self.session = session
        self.tz = tz
        self.env_hint = env_hint
        self.operations_enabled = operations_enabled  # M1 只读：操作接口一律 501，按钮一律禁用
        self._clock = clock
        self._oplog_page = oplog_page
        self._alerts_limit = alerts_limit
        self._stream_factory = stream_factory
        self._grace_s = stream_grace_s
        # 本会话的界面语言（v3）：事件流任务在第一个页面 attach 时创建，继承的是当时的语言；切换语言后事件流不重启，
        # 所以事件流触发的刷新按这里给出的当前偏好设语言，失联原因等控制台文字与页面一致。没有提供就按默认语言。
        self._locale_provider = locale_provider or (lambda: DEFAULT_LOCALE)
        # K 线加大请求的台账（v2-#19 热修）：ConsoleService 给所有会话同一份，预算按（合约, 周期）算；没给就自己一份
        self._supplements = supplements if supplements is not None else K.SupplementBook()
        self.actions = Actions(self, api, clock)

        self.state: dict | None = None
        self.positions: list | None = None
        self.external: list | None = None
        self.oplog: list[dict] = []
        self.alerts: list | None = None
        self.oplog_exhausted = False
        self.watchlist: dict | None = None  # 只有名单页在线时才拉（不属于每页都拉的 PARTS）
        self.trades: dict | None = None  # 逐笔交易、统计、K 线同理：只有对应页面在线时才拉
        self.stats: dict | None = None
        self.candles: dict | None = None
        # candles 里这份数据的合约、周期，以及要不要说明「更早的没有画出 / 没补到」（candlerun.gap_note）。三者与数据一起更新；
        # candles_query 可能已经换了而新数据还没到，页面的标题与提示跟着这里走，不跟着查询参数走
        self.candles_symbol: str | None = None
        self.candles_tf: str | None = None
        self.candles_gap: str | None = None
        self.stats_trades: dict | None = None  # 统计页收益分析用的逐笔（与逐笔交易页的 trades 分开存，互不影响）
        self.trades_query: dict[str, Any] = {}
        self.stats_query: dict[str, Any] = {}
        self.stats_trades_query: dict[str, Any] = {}
        self.candles_query: dict[str, Any] = {"symbol": "BTCUSDT", "tf": "15m", "limit": 200}

        self.fetched_ms: dict[str, int] = {}
        self.versions: dict[str, int] = {part: 0 for part in (*PARTS, "watchlist", "trades", "stats", "candles", "stats_trades")}
        # 引擎模式（P4）：任务页、订单成交页的数据（缺省模式下不拉，一直是 None）
        self.engine_symbols: dict | None = None
        self.engine_symbol: dict | None = None  # 任务页点开的那一行（GET /engine/symbols/{symbol}）
        self.engine_symbol_query: str | None = None
        self.orders: dict | None = None
        self.engine_fills: dict | None = None
        self.engine_fills_query: dict[str, Any] = {"limit": ENGINE_FILLS_LIMIT}
        self.versions.update({part: 0 for part in ENGINE_PARTS})
        # 第二阶段（C-6）：统计页引擎分组下拉所选的那一种（同 stats_query 的做法记在控制器里）与权益曲线
        self.engine_stats_group: str = EV.ENGINE_STATS_GROUP_DEFAULT
        self.account_history: dict | None = None
        self.versions[ACCOUNT_HISTORY_PART] = 0
        self.errors: dict[str, str] = {}
        self.link = LinkMonitor(clock)
        self.link_version = 0
        self.session_invalid = False
        self.closed = False

        self._attempt_ms: dict[str, int] = {}
        self._lock = asyncio.Lock()
        self._pending: list[tuple[asyncio.Future, frozenset[str]]] = []
        self._clients = 0
        self._stream_task: asyncio.Task | None = None
        self._stop_timer: asyncio.TimerHandle | None = None

    def __repr__(self) -> str:
        return f"LiveController(operator={self.session.operator!r}, lost={self.link.status.lost}, closed={self.closed})"

    def loaded(self, part: str) -> bool:
        return part in self.fetched_ms

    # ------------------------------------------------------------ 视图

    def status_bar(self) -> StatusBar:
        if EV.is_engine(self.state, self.env_hint):  # 引擎模式：另一套字段（P4，接口约定 §6.3）
            return EV.build_engine_status_bar(self.state, self.link.status, now_ms=self._clock.now_ms(),
                                              fetched_ms=self.fetched_ms.get("state"), tz=self.tz, env_hint=self.env_hint)
        return build_status_bar(self.state, self.link.status, now_ms=self._clock.now_ms(), fetched_ms=self.fetched_ms.get("state"),
                                tz=self.tz, env_hint=self.env_hint)

    def buttons(self) -> dict[str, ButtonState]:
        return button_states(self.state, self.link.status, operations_enabled=self.operations_enabled)

    def position_groups(self) -> list[PositionGroup]:
        return group_positions(self.positions, self.external, tz=self.tz)

    def oplog_rows(self) -> list[dict]:
        return oplog_rows(self.oplog, tz=self.tz)

    def alert_rows(self) -> list[dict]:
        return alert_rows(self.alerts, tz=self.tz)

    def watchlist_rows(self) -> list[dict]:
        return watchlist_rows(self.watchlist, tz=self.tz)

    def rejected_rows(self) -> list[dict]:
        return rejected_rows(self.watchlist)

    def watchlist_summary(self) -> dict[str, str]:
        return watchlist_summary(self.watchlist, now_ms=self._clock.now_ms(), tz=self.tz)

    def is_engine(self) -> bool:
        """内核是不是引擎模式（``engineviews.is_engine``：看 ``/state.env``，还没有状态时看登录时探测到的环境）。"""
        return EV.is_engine(self.state, self.env_hint)

    def kline_query(self) -> dict[str, Any]:
        """K 线页进页时用的查询。缺省模式就是记住的 ``candles_query``（原样）。引擎模式下周期只有设置里的短周期、长周期：
        记住的周期不是其中之一时换成短周期（引擎还没拿到设置时保留原样）。"""
        query = dict(self.candles_query)
        if EV.is_engine(self.state, self.env_hint):
            frames = [tf for tf, _ in EV.kline_timeframes(self.state)]
            short = EV.default_kline_tf(self.state)
            if short is not None and query.get("tf") not in frames:
                query["tf"] = short
        return query

    # ------------------------------------------------------------ 拉取

    async def refresh_watchlist(self) -> None:
        """名单页用：向内核要 ``GET /watchlist``。传输失败照样算失联；内核回错误（比如老版本没有这个接口）只记在 errors 里。"""
        if self.closed or self.session_invalid:
            return
        async with self._lock:
            if self.closed or self.session_invalid:
                return
            self._attempt_ms["watchlist"] = self._clock.now_ms()
            try:
                result: Any = await self.api.watchlist(self.session.token)
            except Exception as exc:  # noqa: BLE001 - 分类交给 _absorb
                result = exc
            if self.closed:
                return
            self._absorb([("watchlist", result, self._store)])

    async def refresh_watchlist_if_due(self, *, max_age_s: float) -> bool:
        last = self._attempt_ms.get("watchlist")
        if last is not None and self._clock.now_ms() - last < max_age_s * 1000:
            return False
        await self.refresh_watchlist()
        return True

    async def _refresh_extra(self, part: str, fetch: Callable[[], Any]) -> None:
        """页面专属数据（逐笔交易、统计、K 线）的拉取：与名单同一套规则（传输失败算失联，内核回错误只记在 errors 里）。"""
        if self.closed or self.session_invalid:
            return
        async with self._lock:
            if self.closed or self.session_invalid:
                return
            self._attempt_ms[part] = self._clock.now_ms()
            try:
                result: Any = await fetch()
            except Exception as exc:  # noqa: BLE001 - 分类交给 _absorb
                result = exc
            if self.closed:
                return
            self._absorb([(part, result, self._store)])

    async def _extra_if_due(self, part: str, refresh: Callable[[], Any], max_age_s: float) -> bool:
        last = self._attempt_ms.get(part)
        if last is not None and self._clock.now_ms() - last < max_age_s * 1000:
            return False
        await refresh()
        return True

    async def refresh_trades(self, query: dict[str, Any] | None = None) -> None:
        """逐笔交易页用：``query`` 是 ``GET /trades`` 的筛选参数；给了就记住，之后定时刷新沿用。"""
        if query is not None:
            self.trades_query = dict(query)
        wanted = dict(self.trades_query)
        await self._refresh_extra("trades", lambda: self.api.trades(self.session.token, **wanted))

    async def refresh_trades_if_due(self, *, max_age_s: float) -> bool:
        return await self._extra_if_due("trades", self.refresh_trades, max_age_s)

    async def refresh_stats(self, query: dict[str, Any] | None = None, *, engine_group: str | None = None) -> None:
        """统计页用：``query`` 是时间范围（since_ms、until_ms）。按模型、归属、方向、合约各要一次分组，总览与混合仓取第一次的。

        第二阶段（C-6，§10 R-20 ②）：缺省模式的请求与结果形状完全不变。引擎模式下四张分组表照旧，另外只多要当前选中的那一种
        引擎分组（``engine_group`` 给了就记住，缺省「程序」），结果另存 ``engine_groups``（``{"by", "groups"}``），并保留
        第一份响应里的 ``engine_cost``、``engine_extra``。"""
        if query is not None:
            self.stats_query = dict(query)
        if engine_group in EV.ENGINE_STATS_GROUPS:
            self.engine_stats_group = engine_group
        wanted = dict(self.stats_query)
        engine = EV.is_engine(self.state, self.env_hint)
        chosen = self.engine_stats_group

        async def fetch() -> dict:
            token = self.session.token
            groups = (*STATS_GROUPS, chosen) if engine else STATS_GROUPS
            results = await asyncio.gather(*(self.api.stats(token, group_by=g, **wanted) for g in groups),
                                           return_exceptions=True)
            failures = [r for r in results if isinstance(r, BaseException)]
            if failures:
                raise next((f for f in failures if isinstance(f, KernelUnreachable)), failures[0])
            first = results[0] if isinstance(results[0], dict) else {}
            out = {"overall": first.get("overall"), "mixed": first.get("mixed"),
                   "groups": {g: (r.get("groups") if isinstance(r, dict) else None) for g, r in zip(STATS_GROUPS, results)}}
            if engine:
                last = results[-1] if isinstance(results[-1], dict) else {}
                out.update({"engine_cost": first.get("engine_cost"), "engine_extra": first.get("engine_extra"),
                            "engine_groups": {"by": chosen, "groups": last.get("groups")}})
            return out

        await self._refresh_extra("stats", fetch)

    async def refresh_stats_if_due(self, *, max_age_s: float) -> bool:
        return await self._extra_if_due("stats", self.refresh_stats, max_age_s)

    async def refresh_stats_trades(self, query: dict[str, Any] | None = None) -> None:
        """统计页收益分析用（v3）：与统计同一时间范围（since_ms、until_ms）的逐笔，按平仓时间新的在前，最多 STATS_TRADES_LIMIT 笔
        （内核的单次上限；``total`` 更大时页面写明「仅含最近 N 笔」）。``query`` 给了就记住，之后定时刷新沿用。
        数据放在 ``stats_trades``，版本号与错误也按这个部分记；逐笔交易页的 ``trades`` 与 ``trades_query`` 不受影响。"""
        if query is not None:
            self.stats_trades_query = dict(query)
        wanted = {**self.stats_trades_query, "limit": STATS_TRADES_LIMIT, "order": "desc"}
        await self._refresh_extra("stats_trades", lambda: self.api.trades(self.session.token, **wanted))

    async def refresh_stats_trades_if_due(self, *, max_age_s: float) -> bool:
        return await self._extra_if_due("stats_trades", self.refresh_stats_trades, max_age_s)

    async def refresh_candles(self, query: dict[str, Any] | None = None) -> None:
        """K 线页用：``query`` 是 ``{"symbol","tf"}``（可带 limit）。入库的是最新的连续一段（见 ``_fetch_candles``）。"""
        if query is not None:
            self.candles_query = dict(query)
        wanted = dict(self.candles_query)
        await self._refresh_extra("candles", lambda: self._fetch_candles(wanted))

    async def _fetch_candles(self, wanted: dict[str, Any]) -> Any:
        """K 线的一次拉取（v2-#19 热修，规则见 ``candlerun``）：先按页面的参数要一次（基础请求）；内核给的序列停在过去或有洞、
        而且加大能补上时，按台账的预算再要一次 ``limit=MORE_LIMIT``；返回最新的连续一段。健康的序列只有基础请求，回答原样返回。
        基础请求失败照旧向上抛（错误、失联都由 ``_absorb`` 判定）。"""
        token = self.session.token
        base = await self.api.candles(token, **wanted)
        if self.closed:  # 基础请求在途时会话结束了：结果不会入库，也不再为它发加大请求
            return base
        if EV.is_engine(self.state, self.env_hint):  # 引擎模式：周期表不同，不发加大请求（P4）
            return self._engine_candles(base, wanted)
        symbol, tf, limit = wanted.get("symbol"), wanted.get("tf"), wanted.get("limit")
        if not isinstance(limit, int) or isinstance(limit, bool):
            limit = K.DEFAULT_LIMIT
        asked = None
        if K.wants_more(base, tf, limit, self._clock.now_ms()):
            asked = await self._supplement_candles(token, wanted, K.last_open(base))
            if self.closed:  # 加大请求在途时会话结束了：结果不会入库，下面三项也不动（它们说的是库里那份数据）
                return base
        view = K.compose(base, asked.data if asked is not None else None, tf, limit)
        # 紧接着由 _absorb 把 view 入库，这三项与它同步
        self.candles_symbol = symbol if isinstance(symbol, str) else None
        self.candles_tf = tf if isinstance(tf, str) else None
        self.candles_gap = K.gap_note(base, view, limit, failed=asked is not None and asked.failures > 0)
        return view

    async def _supplement_candles(self, token: str, wanted: dict[str, Any], base_last_ms: int | None) -> K.Supplement:
        """按预算发加大请求，返回这个（合约, 周期）的台账（``data`` 是手上最新的连续段，可能是别的会话刚要到的；还没有就是 None）。

        发之前先占位（``reserve``）：请求被取消（页面关了）、处理结果时出错，下一次轮询也不会重发。等锁的时候本会话结束了
        或令牌失效了，就不发。
        加大请求失败只记日志并退避，不向上抛：同一次拉取里基础请求刚成功，内核是活着的，不因这一次判失联；
        内核真的挂了，下一次基础请求会照常判定。内核回答了但没补上（``Supplement.took`` 记成没补到）同样记日志。日志有节制：
        连续没补到的第 1 次记一条，之后每 12 次（退避到 5 分钟后约一小时）一条。例外是令牌失效（401）：那是本会话的事，
        不记在大家共用的台账上（只让这个合约隔 ``REVOKED_HOLD_MS`` 再发），向上抛，由 ``_absorb`` 作废会话。"""
        entry = self._supplements.entry(wanted.get("symbol"), wanted["tf"], self._clock.now_ms())
        async with entry.lock:
            now = self._clock.now_ms()
            if not (self.closed or self.session_invalid) and entry.should_ask(base_last_ms, now):
                before = entry.not_before_ms
                entry.reserve(now)
                try:
                    more = await self.api.candles(token, **{**wanted, "limit": K.MORE_LIMIT})
                    now = self._clock.now_ms()
                    entry.took(more, now)
                    reason = "内核回答了，但没有补上最新的 K 线" if entry.failures else None
                except Exception as exc:  # noqa: BLE001 - 没补到：退避后再试
                    now = self._clock.now_ms()
                    if isinstance(exc, KernelError) and exc.is_session_invalid:
                        entry.not_before_ms = max(before, now + K.REVOKED_HOLD_MS)
                        raise
                    entry.failed(now)
                    known = isinstance(exc, (KernelError, KernelUnreachable))  # 这两类的文字里没有令牌；其余只记类名
                    reason = f"{type(exc).__name__}: {exc}" if known else type(exc).__name__
                if reason is not None and (entry.failures == 1 or entry.failures % 12 == 0):
                    log.warning("K 线加大请求失败（%s %s），%d 秒后才会再试：%s", wanted.get("symbol"), entry.tf,
                                (entry.not_before_ms - now) // 1000, reason)
        return entry

    async def refresh_candles_if_due(self, *, max_age_s: float) -> bool:
        return await self._extra_if_due("candles", self.refresh_candles, max_age_s)

    def _engine_candles(self, base: Any, wanted: dict[str, Any]) -> Any:
        """引擎模式的 K 线（P4）：周期按 ``ENGINE_PERIOD_MS``（八个周期）取最新的连续一段，DMR 用引擎记下的原值、不做推断
        （``dmr_window=None``）。不发加大请求（v2-#19 的台账只认缺省模式的两个周期）。"""
        symbol, tf, limit = wanted.get("symbol"), wanted.get("tf"), wanted.get("limit")
        if not isinstance(limit, int) or isinstance(limit, bool):
            limit = K.DEFAULT_LIMIT
        view = K.compose(base, None, tf, limit, periods=EV.ENGINE_PERIOD_MS, dmr_window=None)
        self.candles_symbol = symbol if isinstance(symbol, str) else None
        self.candles_tf = tf if isinstance(tf, str) else None
        self.candles_gap = K.gap_note(base, view, limit)
        return view

    # ------------------------------------------------------------ 引擎模式的页面数据（P4；缺省模式下没有页面调用，内核也答 404）

    async def refresh_engine_symbols(self) -> None:
        """多币种任务页：``GET /engine/symbols``。规则同名单（传输失败算失联，内核回错误只记在 errors 里）。"""
        await self._refresh_extra("engine_symbols", lambda: self.api.engine_symbols(self.session.token))

    async def refresh_engine_symbols_if_due(self, *, max_age_s: float) -> bool:
        return await self._extra_if_due("engine_symbols", self.refresh_engine_symbols, max_age_s)

    async def refresh_engine_symbol(self, symbol: str | None = None, *, cycles: int = ENGINE_SYMBOL_CYCLES) -> None:
        """任务页点开一行：``GET /engine/symbols/{symbol}?cycles=``。只在点开时拉；``symbol`` 给了就记住。"""
        if symbol is not None:
            self.engine_symbol_query = symbol
        wanted = self.engine_symbol_query
        if wanted is None:
            return
        await self._refresh_extra("engine_symbol", lambda: self.api.engine_symbol(self.session.token, wanted, cycles=cycles))

    async def refresh_orders(self) -> None:
        """订单成交页的订单页签：``GET /orders``（整个对象：``system``、``exchange_algo``、``snapshot_ms``）。"""
        await self._refresh_extra("orders", lambda: self.api.orders(self.session.token))

    async def refresh_orders_if_due(self, *, max_age_s: float) -> bool:
        return await self._extra_if_due("orders", self.refresh_orders, max_age_s)

    async def refresh_engine_fills(self, query: dict[str, Any] | None = None) -> None:
        """订单成交页的成交页签：``GET /engine/fills``（缺省 ``limit=200``）；``query`` 给了就记住。"""
        if query is not None:
            self.engine_fills_query = {"limit": ENGINE_FILLS_LIMIT, **query}
        wanted = dict(self.engine_fills_query)
        await self._refresh_extra("engine_fills", lambda: self.api.engine_fills(self.session.token, **wanted))

    async def refresh_engine_fills_if_due(self, *, max_age_s: float) -> bool:
        return await self._extra_if_due("engine_fills", self.refresh_engine_fills, max_age_s)

    async def refresh_account_history(self) -> None:
        """统计页的权益曲线（第二阶段 C-6）：``GET /engine/account_history``，最近 7 天、最多 500 点。只有统计页在线时才拉。"""
        since = max(self._clock.now_ms() - ACCOUNT_HISTORY_WINDOW_MS, 0)
        await self._refresh_extra(ACCOUNT_HISTORY_PART, lambda: self.api.engine_account_history(
            self.session.token, since_ms=since, max_points=ACCOUNT_HISTORY_POINTS))

    async def refresh_account_history_if_due(self, *, max_age_s: float) -> bool:
        return await self._extra_if_due(ACCOUNT_HISTORY_PART, self.refresh_account_history, max_age_s)

    async def refresh(self, parts: Iterable[str] = PARTS) -> None:
        """重新拉取指定的部分。同一时刻只飞一个批次；要的部分已被排队/在飞的批次覆盖就直接等它。"""
        wanted = frozenset(p for p in parts if p in PARTS)
        if not wanted or self.closed or self.session_invalid:
            return
        task = self._joinable(wanted)
        if task is None:
            task = asyncio.ensure_future(self._locked_batch(wanted))
            self._pending.append((task, wanted))
            task.add_done_callback(self._forget)
        await asyncio.shield(task)  # 调用方被取消（比如页面关了）不影响这个批次跑完，链路状态照常更新

    async def refresh_if_due(self, parts: Iterable[str] = PARTS, *, max_age_s: float) -> bool:
        """只刷新「最近一次尝试距今已不短于 max_age_s」的部分（失败的尝试也算，避免内核挂了时连环敲）。返回是否发起了刷新。"""
        now = self._clock.now_ms()
        wanted = set(parts)
        due = [p for p in PARTS if p in wanted and (p not in self._attempt_ms or now - self._attempt_ms[p] >= max_age_s * 1000)]
        if not due:
            return False
        await self.refresh(due)
        return True

    async def load_more_oplog(self) -> None:
        """翻更旧的一页操作日志（按 before_id）。到头或已达上限就不再请求。"""
        ids = [i for i in map(_item_id, self.oplog) if i is not None]
        if self.closed or self.session_invalid or self.oplog_exhausted or not ids or len(self.oplog) >= OPLOG_CAP:
            return
        before_id = min(ids)

        async def fetch() -> None:
            try:
                page = await self.api.oplog(self.session.token, limit=self._oplog_page, before_id=before_id)
            except Exception as exc:  # noqa: BLE001 - 分类交给 _absorb
                self._absorb([("oplog", exc, self._store_older_oplog)])
            else:
                self._absorb([("oplog", page, self._store_older_oplog)])

        async with self._lock:
            if self.closed or self.session_invalid:
                return
            await fetch()

    async def handle_frame(self, frame: Any) -> None:
        """事件流的一帧：只重新拉它可能改变的部分。"""
        parts = refresh_parts_for_frame(frame)
        if parts:
            with locale_scope(self._locale_provider()):
                await self.refresh(parts)

    async def handle_connected(self) -> None:
        """事件流（重）连上：断线期间错过的帧靠这次全量刷新补上。"""
        with locale_scope(self._locale_provider()):
            await self.refresh(PARTS)

    # ------------------------------------------------------------ 批次

    def _joinable(self, wanted: frozenset[str]) -> asyncio.Future | None:
        for task, parts in reversed(self._pending):
            if not task.done() and wanted <= parts:
                return task
        return None

    def _forget(self, task: asyncio.Future) -> None:
        self._pending = [(t, p) for (t, p) in self._pending if t is not task]

    async def _locked_batch(self, wanted: frozenset[str]) -> None:
        async with self._lock:
            if self.closed or self.session_invalid:
                return
            parts = [p for p in PARTS if p in wanted]
            started = self._clock.now_ms()
            for part in parts:
                self._attempt_ms[part] = started
            results = await asyncio.gather(*(self._fetch(p) for p in parts), return_exceptions=True)
            if self.closed:
                return
            self._absorb([(p, r, self._store) for p, r in zip(parts, results)])

    async def _fetch(self, part: str) -> Any:
        token = self.session.token
        if part == "state":
            return await self.api.state(token)
        if part == "positions":
            return await self.api.positions(token)
        if part == "external":
            return await self.api.positions_external(token)
        if part == "oplog":
            return await self.api.oplog(token, limit=self._oplog_page)
        return await self.api.alerts(token, limit=self._alerts_limit)

    # ------------------------------------------------------------ 结果入库

    def _absorb(self, outcomes: list[tuple[str, Any, Callable[[str, Any], None]]]) -> None:
        unreachable: KernelUnreachable | None = None
        alive = False
        for part, result, store in outcomes:
            if isinstance(result, KernelUnreachable):
                unreachable = unreachable or result
            elif isinstance(result, KernelError):
                alive = True
                if result.is_session_invalid:
                    self._invalidate()
                else:
                    self.errors[part] = result.message or result.code
            elif isinstance(result, BaseException):
                if not isinstance(result, Exception):
                    raise result
                log.error("读取 %s 时出现未预期的错误", part, exc_info=result)
                self.errors[part] = tr("内部错误（{name}）").format(name=type(result).__name__)
            else:
                alive = True
                store(part, result)
        if unreachable is not None:
            self._mark_link(lost=True, reason=unreachable.reason, kind=unreachable.kind)
        elif alive:
            self._mark_link(lost=False)
        if alive:
            self.session.last_seen_ms = self._clock.now_ms()  # 内核收到了带令牌的请求：它那边的闲置计时已重置，本地同步

    def _mark_link(self, *, lost: bool, reason: str = "", kind: str = "connect") -> None:
        before = self.link.status.lost
        after = self.link.record_failure(reason, kind) if lost else self.link.record_ok()
        if before != after.lost:
            self.link_version += 1

    def _store(self, part: str, data: Any) -> None:
        first = part not in self.fetched_ms
        self.fetched_ms[part] = self._clock.now_ms()
        self.errors.pop(part, None)
        if part == "oplog":
            merged = merge_oplog(self.oplog, data)
            changed = merged != self.oplog
            self.oplog = merged
            if first:
                self.oplog_exhausted = not isinstance(data, list) or len(data) < self._oplog_page
        else:
            attr = _ATTRS[part]
            changed = getattr(self, attr) != data
            setattr(self, attr, data)
            if part == "state" and isinstance(data, dict) and isinstance(data.get("env"), str) and data["env"]:
                self.env_hint = data["env"]
        if changed or first:
            self.versions[part] += 1

    def _store_older_oplog(self, part: str, page: Any) -> None:
        self.errors.pop(part, None)
        merged = merge_oplog(self.oplog, page)
        changed = merged != self.oplog
        self.oplog = merged
        self.oplog_exhausted = not isinstance(page, list) or len(page) < self._oplog_page or len(merged) >= OPLOG_CAP
        if changed:
            self.versions["oplog"] += 1

    def _invalidate(self) -> None:
        if not self.session_invalid:
            self.session_invalid = True
            self.link_version += 1
            self._stop_stream()

    # ------------------------------------------------------------ 事件流的生命周期

    def attach(self) -> None:
        """一个页面上线。第一个页面到达时启动事件流。"""
        self._clients += 1
        self._cancel_stop_timer()
        if self._stream_factory is not None and self._stream_task is None and not self.closed and not self.session_invalid:
            task = asyncio.get_running_loop().create_task(self._stream_factory(self).run(), name="console-events")
            task.add_done_callback(self._stream_done)
            self._stream_task = task

    def detach(self) -> None:
        """一个页面下线。最后一个走了之后过一小段宽限期再停事件流（换页不会反复重连）。"""
        self._clients = max(0, self._clients - 1)
        if self._clients > 0:
            return
        if self._grace_s <= 0:
            self._stop_stream()
        else:
            self._cancel_stop_timer()
            self._stop_timer = asyncio.get_running_loop().call_later(self._grace_s, self._stop_if_idle)

    def _stop_if_idle(self) -> None:
        self._stop_timer = None
        if self._clients == 0:
            self._stop_stream()

    def _cancel_stop_timer(self) -> None:
        if self._stop_timer is not None:
            self._stop_timer.cancel()
            self._stop_timer = None

    def _stop_stream(self) -> None:
        task, self._stream_task = self._stream_task, None
        if task is not None:
            task.cancel()

    def _stream_done(self, task: asyncio.Task) -> None:
        if self._stream_task is task:
            self._stream_task = None
        if not task.cancelled() and task.exception() is not None:
            log.error("事件流任务异常退出", exc_info=task.exception())

    def close_nowait(self) -> list[asyncio.Future]:
        """会话结束（退出登录、令牌失效、过期、控制台关闭）：停事件流、取消在途批次，之后不再拉取。返回被取消的任务，要等它们收尾就 await。"""
        self.closed = True
        self._cancel_stop_timer()
        tasks = [t for t in (self._stream_task, *(t for t, _ in self._pending)) if t is not None]
        self._stop_stream()
        for task in tasks:
            task.cancel()
        return tasks

    async def aclose(self) -> None:
        tasks = self.close_nowait()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


class HealthProbe:
    """登录页用：没有令牌，只看 GET /health——内核在不在、是什么环境（失联时登录页也能标注「替身环境」）。"""

    def __init__(self, api: KernelApi, clock: Clock) -> None:
        self._api = api
        self.link = LinkMonitor(clock)
        self.env: str | None = None

    async def check(self) -> None:
        try:
            data = await self._api.health()
        except KernelUnreachable as exc:
            self.link.record_failure(exc.reason, exc.kind)
            return
        except KernelError:
            self.link.record_ok()  # 内核回了错误：它活着
            return
        except Exception:  # noqa: BLE001
            log.exception("探测内核时出现未预期的错误")
            return
        self.link.record_ok()
        env = data.get("env") if isinstance(data, dict) else None
        if isinstance(env, str) and env:
            self.env = env

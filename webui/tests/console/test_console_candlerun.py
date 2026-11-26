"""K 线序列的连续段与新鲜度（v2-#19 热修）：纯逻辑 ``dmr_console.candlerun`` 与控制器里的加大请求预算。

背景：内核 ``GET /candles`` 只有在账本里不足 ``limit`` 根时才向交易所补最新的一段。内核不监控的合约，账本里留着 200 根以上的
旧 K 线时，页面拿到的就是旧的（中间还可能有洞）。控制台的办法：序列停在过去或有洞时再要一次 ``limit=1000``，只留最新的
连续一段。这里的用例：

- 纯逻辑：连续段、「该补了 / 落后」的判定（注入时钟）、DMR 置空、成交与止损段按范围裁剪、台账的退避。
- 控制器：用假内核（``kline_kit.KernelModel``）**数请求**——健康序列一次加大请求都没有；陈旧序列每收盘一根正好一次；
  失败后按 60、120、240、300 秒退避（最长 5 分钟）；多个浏览器会话、切换合约与周期共用同一份预算。
- 评审之后补的（文件后半）：请求被取消或处理出错也不重发、台账不丢还在等待的条目、基础请求的新 K 线接在手上那一段后面、
  「更早的没有画出 / 没补到」的标记、令牌失效与会话结束、并发。
- 第二轮评审之后补的（文件末尾）：内核回答了但没补上（它自己向交易所取数失败时照样回 200）不换掉手上更长的一段、算没补到；
  失败日志有节制；台账只存 200 根、容量 256、手上还是最新的不丢、硬上限；时钟跳变；等锁时会话结束不再发；标签跟着这一次拉取。
- 第三轮评审之后补的（文件最末）：没补上的回答接不上手上那一段时（交易所自己的数据里缺了一根）照样换上，图表跟着最新的走。
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import timedelta, timezone
from pathlib import Path

from console_kit import GOOD_TOKEN, START_MS, FakeKernelClient, ManualClock, lost, make_candles
from dmr_console import candlerun as K
from dmr_console.client import KernelError
from dmr_console.live import LiveController
from dmr_console.session import ConsoleSession
from kline_kit import FETCHED, HOUR, MORE, STEP, KernelModel, is_contiguous, newest_closed, opens, response, span, stale_ledger

UTC7 = timezone(timedelta(hours=7))
WEBUI = Path(__file__).resolve().parents[2]
NEWEST = newest_closed(START_MS)  # START_MS 时最新一根已收盘 15m K 线的开盘时间
QUERY = {"symbol": "BTCUSDT", "tf": "15m", "limit": 200}


# ------------------------------------------------------------------ 连续段

def test_the_trailing_run_stops_at_the_first_gap_counted_from_the_newest_bar():
    assert K.trailing_run([], STEP) == []
    assert K.trailing_run([7], STEP) == [7]
    whole = span(0, 5)
    assert K.trailing_run(whole, STEP) == whole
    assert K.trailing_run(span(0, 3) + span(10 * STEP, 4), STEP) == span(10 * STEP, 4)
    assert K.trailing_run(span(0, 3) + span(10 * STEP, 4) + [20 * STEP], STEP) == [20 * STEP]
    assert K.trailing_run([0, STEP, 2 * STEP + 1], STEP) == [2 * STEP + 1]  # 差一毫秒也不算连续
    assert K.trailing_run(span(0, 4, HOUR), HOUR) == span(0, 4, HOUR) and K.trailing_run(span(0, 4, HOUR), STEP) == [3 * HOUR]


def test_open_times_are_sorted_distinct_and_skip_bars_the_chart_cannot_draw():
    data = {"candles": [[3 * STEP, 1, 2, 0.5, 1.5], [STEP, "1", "2", "0.5", "1.5", "9"], [STEP, 1, 2, 0.5, 1.5], None, [1],
                        ["a", 1, 2, 3, 4], [True, 1, 2, 3, 4], [2 * STEP, "x", 1, 1, 1], [4 * STEP, 1, "1e400", 1, 1]]}
    assert K.open_times(data) == [STEP, 3 * STEP] and K.last_open(data) == 3 * STEP
    for junk in (None, {}, [], "x", 5, {"candles": "x"}, {"candles": None}):
        assert K.open_times(junk) == [] and K.last_open(junk) is None


# ------------------------------------------------------------------ 「该补了」与「落后」（注入时钟）

def test_a_newer_bar_is_due_90_seconds_after_it_closed_and_behind_after_180():
    last = NEWEST
    closes_next = last + 2 * STEP  # 下一根的收盘时刻
    assert K.DUE_GRACE_MS == 90_000 and K.BEHIND_GRACE_MS == 180_000 and K.BEHIND_GRACE_MS > K.DUE_GRACE_MS
    assert not K.newer_due(last, "15m", closes_next + 89_999) and K.newer_due(last, "15m", closes_next + 90_000)
    assert not K.behind(last, "15m", closes_next + 179_999) and K.behind(last, "15m", closes_next + 180_000)
    assert not K.newer_due(last, "1h", last + 2 * HOUR + 89_999) and K.newer_due(last, "1h", last + 2 * HOUR + 90_000)
    assert not K.behind(last, "1h", last + 2 * HOUR + 179_999) and K.behind(last, "1h", last + 2 * HOUR + 180_000)
    for last_ms, tf in ((None, "15m"), (last, "5m"), (last, None), ("x", "15m"), (True, "15m")):  # 判断不了就不算
        assert not K.newer_due(last_ms, tf, closes_next + 10 * HOUR) and not K.behind(last_ms, tf, closes_next + 10 * HOUR)


def test_a_series_the_kernel_keeps_up_to_date_is_never_due_or_behind():
    """健康的序列：每根 K 线收盘后内核过几秒（默认 3，最大 60，另有就绪时限 20）才写进账本，其间正好落后一根是正常的。"""
    for delay_ms in (3_000, 23_000, 80_000):
        for offset_ms in range(0, STEP, 1_000):  # 一个周期里的每一秒
            now = NEWEST + STEP + offset_ms
            held = newest_closed(now - delay_ms)  # 内核此刻已有的最新一根
            assert not K.newer_due(held, "15m", now) and not K.behind(held, "15m", now), (delay_ms, offset_ms)


def test_wants_more_only_when_a_larger_request_can_add_something():
    now = START_MS
    fresh = response(span(NEWEST - 199 * STEP, 200))
    assert not K.wants_more(fresh, "15m", 200, now)  # 新鲜又连续：不要
    stale = response(stale_ledger()[-200:])
    assert K.wants_more(stale, "15m", 200, now)  # 满 200 根、停在过去：要
    assert K.wants_more(response(span(NEWEST - 4 * 86_400_000 - 199 * STEP, 200)), "15m", 200, now)  # 没有洞、只是旧：也要
    short = response(stale_ledger()[-150:])
    assert not K.wants_more(short, "15m", 200, now)  # 不足 200 根：内核这次已经自己补过，再要也一样
    assert K.wants_more(short, "15m", 150, now)
    holed = response(span(NEWEST - 500 * STEP, 197) + span(NEWEST - 2 * STEP, 3))
    assert K.wants_more(holed, "15m", 200, now)  # 新鲜，但前面有洞、只有 3 根
    assert K.KERNEL_FETCH_BARS == FETCHED == 98
    nearly = response(span(NEWEST - 500 * STEP, 103) + span(NEWEST - 96 * STEP, 97))
    enough = response(span(NEWEST - 500 * STEP, 102) + span(NEWEST - 97 * STEP, 98))
    assert K.wants_more(nearly, "15m", 200, now) and not K.wants_more(enough, "15m", 200, now)  # 已有 98 根：再要也不会更长
    assert K.MORE_LIMIT == MORE == 1000
    assert not K.wants_more(response(span(NEWEST - 5000 * STEP, 1000)), "15m", 1000, now)  # 已经是上限：没法再加大
    assert not K.wants_more(stale, "5m", 200, now) and not K.wants_more(stale, None, 200, now)  # 不认识的周期
    for junk in (None, {}, [], "x", {"candles": "x"}, {"candles": []}, {"candles": [None] * 200}):
        assert not K.wants_more(junk, "15m", 200, now)


# ------------------------------------------------------------------ 只留连续的一段

def test_contiguous_returns_the_very_same_object_when_there_is_nothing_to_trim():
    healthy = response(span(NEWEST - 199 * STEP, 200))
    assert K.contiguous(healthy, "15m", 200) is healthy and K.contiguous(healthy, "15m") is healthy
    sample = make_candles()  # 既有样例（6 根，开盘时间不在整点上）：一字不改
    assert K.contiguous(sample, "15m", 200) is sample
    broken = {"candles": [None, [1], ["a", 1, 2, 3, 4]], "dmr": 5, "trades": [None], "stops": [3]}
    for junk in (None, {}, [], "x", {"candles": "x"}, broken):
        assert K.contiguous(junk, "15m", 200) is junk
    assert K.contiguous(response(stale_ledger()), "5m", 200)["candles"] == response(stale_ledger())["candles"]  # 不认识的周期：不动


def test_contiguous_keeps_the_trailing_run_and_blanks_the_dmr_values_that_used_bars_before_the_hole():
    older, newer = span(NEWEST - 400 * STEP, 50), span(NEWEST - 29 * STEP, 30)
    data = response(older + newer)
    kept = K.contiguous(data, "15m", 200)
    assert opens(kept) == newer and kept["candles"] == data["candles"][50:]
    # 内核的 DMR 第 i 个值用到第 i−12 到第 i 根：这一段的前 12 根都沾了洞之前的 K 线 → 置空；第 13 根起原样
    assert K.DMR_WINDOW == {"15m": 12, "1h": 6}
    assert kept["dmr"] == [[t, None] for t in newer[:12]] + [[t, float(50 + i)] for i, t in enumerate(newer) if i >= 12]
    assert data["dmr"][50] == [newer[0], 50.0]  # 入参没被改
    hourly = response(span(0, 20, HOUR) + span(100 * HOUR, 10, HOUR), tf="1h")
    kept = K.contiguous(hourly, "1h")
    assert [v for _, v in kept["dmr"]] == [None] * 6 + [26.0, 27.0, 28.0, 29.0]
    short = K.contiguous(response(older + newer[-5:]), "15m")  # 这一段比 12 根还短：全部为空
    assert [v for _, v in short["dmr"]] == [None] * 5


def test_contiguous_starting_at_the_first_returned_bar_leaves_the_kernels_own_nulls_alone():
    """这一段从内核回答的第一根就开始、只是超出了要的根数：开头几根的 DMR 是用真实的前序 K 线算的，保留。"""
    times = span(NEWEST - 299 * STEP, 300)
    kept = K.contiguous(response(times), "15m", 200)
    assert opens(kept) == times[100:] and kept["dmr"] == [[t, float(100 + i)] for i, t in enumerate(times[100:])]
    # 洞后面的一段比要的根数长：被置空的那 12 根在所示范围之外，所示的都保留
    older, newer = span(NEWEST - 900 * STEP, 50), span(NEWEST - 249 * STEP, 250)
    kept = K.contiguous(response(older + newer), "15m", 200)
    assert opens(kept) == newer[50:] and all(value is not None for _, value in kept["dmr"])
    kept = K.contiguous(response(older + newer), "15m", 245)  # 所示范围里还剩 7 根被污染的
    assert [v for _, v in kept["dmr"]][:8] == [None] * 7 + [50.0 + 12]


def test_contiguous_drops_trades_and_stops_before_the_shown_range_by_the_kernels_own_rule():
    older, newer = span(NEWEST - 400 * STEP, 50), span(NEWEST - 29 * STEP, 30)
    first = newer[0]
    trades = [{"position_id": 1, "open_ms": older[3], "close_ms": older[9], "open_price": 1, "close_price": 2},  # 整笔在洞之前
              {"position_id": 2, "open_ms": older[40], "close_ms": first, "open_price": 1, "close_price": 2},  # 平仓正好在首根
              {"position_id": 3, "open_ms": newer[2], "close_ms": newer[5] + 1, "open_price": 1, "close_price": 2}]
    stops = [{"position_id": 1, "price": "9", "from_ms": older[3], "to_ms": older[9]},  # 洞之前就结束了
             {"position_id": 2, "price": "9", "from_ms": older[40], "to_ms": first - 1},  # 首根之前一毫秒结束
             {"position_id": 2, "price": "8", "from_ms": older[45], "to_ms": first},
             {"position_id": 3, "price": "7", "from_ms": older[45], "to_ms": None}]  # 未结束：保留
    kept = K.contiguous(response(older + newer, trades=trades, stops=stops), "15m", 200)
    assert [t["position_id"] for t in kept["trades"]] == [2, 3]
    assert [(s["position_id"], s["price"]) for s in kept["stops"]] == [(2, "8"), (3, "7")]
    odd = {**response(older + newer), "trades": [None, {"close_ms": "x"}, {"open_ms": 5}], "stops": [3, {"to_ms": "x"}]}
    kept = K.contiguous(odd, "15m")  # 判断不了早晚的条目原样留给下游（下游本来就会跳过）
    assert kept["trades"] == odd["trades"] and kept["stops"] == odd["stops"]


def test_contiguous_treats_an_undrawable_bar_as_a_hole_is_idempotent_and_keeps_other_keys():
    times = span(NEWEST - 9 * STEP, 10)
    data = response(times)
    data["candles"][4][2] = "x"  # 第 5 根画不出来：它之后的才算连续
    data["extra"] = {"kept": True}
    kept = K.contiguous(data, "15m", 200)
    assert opens(kept) == times[5:] and kept["extra"] == {"kept": True} and len(kept["dmr"]) == 5
    assert K.contiguous(kept, "15m", 200) is kept  # 再裁一次：没有要改的
    again = K.contiguous(kept, "15m", 3)
    assert opens(again) == times[7:] and K.contiguous(again, "15m", 3) is again
    assert K.contiguous(data, "15m", 0) == kept and K.contiguous(data, "15m", None) == kept  # 没给根数：只裁连续段


# ------------------------------------------------------------------ 画哪一份

def test_compose_prefers_the_newer_run_then_the_longer_one_and_always_takes_trades_and_stops_from_the_base():
    stop = {"position_id": 1, "price": "9", "from_ms": NEWEST - 600 * STEP, "to_ms": None}
    old_trade = {"position_id": 1, "open_ms": NEWEST - 700 * STEP, "close_ms": NEWEST - 600 * STEP, "open_price": 1, "close_price": 2}
    new_trade = {"position_id": 2, "open_ms": NEWEST - 9 * STEP, "close_ms": NEWEST - 3 * STEP, "open_price": 1, "close_price": 2}
    base = response(stale_ledger()[-200:], trades=[old_trade, new_trade], stops=[stop])
    assert K.compose(base, None, "15m", 200) == K.contiguous(base, "15m", 200)
    fresh = span(NEWEST - 97 * STEP, 98)
    extra = {"candles": K.contiguous(response(stale_ledger() + fresh), "15m")["candles"],
             "dmr": K.contiguous(response(stale_ledger() + fresh), "15m")["dmr"]}
    view = K.compose(base, extra, "15m", 200)
    assert opens(view) == fresh and view["dmr"] == extra["dmr"] and [v for _, v in view["dmr"]][:13] == [None] * 12 + [312.0]
    assert view["trades"] == [new_trade] and view["stops"] == [stop]  # 成交、止损段取 base，再按所示范围裁剪
    assert view["candles"] is not extra["candles"]  # 不把台账里的列表直接交出去
    assert opens(K.compose(base, extra, "15m", 50)) == fresh[-50:]
    # 一样新：取更长的；再一样：取 base
    short_base = response(span(NEWEST - 500 * STEP, 197) + fresh[-3:], stops=[stop])
    assert opens(K.compose(short_base, extra, "15m", 200)) == fresh
    assert opens(K.compose(short_base, {"candles": extra["candles"][-2:], "dmr": []}, "15m", 200)) == fresh[-3:]
    same = response(fresh)
    assert K.compose(same, {"candles": list(same["candles"]), "dmr": list(same["dmr"])}, "15m", 200) is same
    # 台账里的比 base 旧、两段之间还隔着洞：用 base（首尾相接的情形见下面「接上」的用例）
    newer_base = response(span(NEWEST - 500 * STEP, 197) + span(NEWEST + 2 * STEP, 3))
    assert opens(K.compose(newer_base, extra, "15m", 200)) == span(NEWEST + 2 * STEP, 3)
    for junk in (None, {}, [], "x", {"candles": "x"}):
        assert K.compose(base, junk, "15m", 200) == K.contiguous(base, "15m", 200)
        assert K.compose(junk, None, "15m", 200) is junk


# ------------------------------------------------------------------ 台账：什么时候可以再发加大请求

def test_a_supplement_is_asked_once_per_closed_bar_and_never_twice_within_a_minute():
    now = START_MS
    entry = K.Supplement("15m")
    assert entry.data is None and entry.should_ask(NEWEST - 400 * STEP, now)
    entry.took(response(stale_ledger() + span(NEWEST - 97 * STEP, 98)), now)
    assert entry.last_ms == NEWEST and entry.failures == 0 and set(entry.data) == {"candles", "dmr"}
    assert opens(entry.data) == span(NEWEST - 97 * STEP, 98)  # 只留连续的一段
    due = NEWEST + 2 * STEP + K.DUE_GRACE_MS
    assert not entry.should_ask(NEWEST - 400 * STEP, now + 1) and not entry.should_ask(NEWEST - 400 * STEP, due - 1)
    assert entry.should_ask(NEWEST - 400 * STEP, due)  # 下一根收盘 90 秒后
    # 基础请求里出现了更新的一根（监控中的合约）：不用等 90 秒，但离上一次至少 60 秒
    assert not entry.should_ask(NEWEST + STEP, now + K.RETRY_MS - 1) and entry.should_ask(NEWEST + STEP, now + K.RETRY_MS)
    assert not entry.should_ask(NEWEST, now + K.RETRY_MS) and not entry.should_ask(None, now + K.RETRY_MS)


def test_failures_back_off_from_one_minute_doubling_up_to_five_minutes():
    now = START_MS
    entry = K.Supplement("15m")
    waits = []
    for _ in range(7):
        entry.failed(now)
        waits.append(entry.not_before_ms - now)
        assert not entry.should_ask(NEWEST, entry.not_before_ms - 1) and entry.should_ask(NEWEST, entry.not_before_ms)
        now = entry.not_before_ms
    assert waits == [60_000, 120_000, 240_000, 300_000, 300_000, 300_000, 300_000] and entry.failures == 7
    assert K.RETRY_CAP_MS == 300_000 and K.RETRY_MS <= K.RETRY_CAP_MS < STEP  # 恢复之后最多再等 5 分钟，两个周期都一样
    hourly = K.Supplement("1h")
    for _ in range(8):
        hourly.failed(now)
    assert hourly.not_before_ms - now == K.RETRY_CAP_MS
    for _ in range(2000):  # 连续失败再多也不出错、不超过上限
        hourly.failed(now)
    assert hourly.not_before_ms - now == K.RETRY_CAP_MS and hourly.failures == 2008
    # 回来的还是旧的（内核补不了）：算没补到；但比手上的新就留着
    stale = response(stale_ledger())
    entry.took(stale, now)
    assert entry.failures == 8 and entry.last_ms == max(stale_ledger()) and entry.not_before_ms == now + K.RETRY_CAP_MS
    entry.took(None, now)
    assert entry.failures == 9 and entry.last_ms == max(stale_ledger())
    # 补到了：次数清零，60 秒后才可能再发
    now += STEP
    fresh = response(span(newest_closed(now) - 97 * STEP, 98))
    entry.took(fresh, now)
    assert entry.failures == 0 and entry.not_before_ms == now + K.RETRY_MS and entry.last_ms == newest_closed(now)
    entry.took(stale, now + 1)  # 更旧的结果不覆盖更新的
    assert entry.last_ms == newest_closed(now) and opens(entry.data) == opens(fresh)


def test_the_book_keeps_one_entry_per_symbol_and_timeframe_and_forgets_the_least_recently_used():
    book = K.SupplementBook(capacity=3)
    now = START_MS
    first = book.entry("BTCUSDT", "15m", now)
    assert book.entry(" btcusdt ", "15m", now) is first and book.entry("BTCUSDT", "1h", now) is not first
    assert first.tf == "15m" and book.entry("BTCUSDT", "1h", now).tf == "1h"
    book.entry("ETHUSDT", "15m", now)
    assert book.entry("BTCUSDT", "15m", now) is first  # 刚用过
    book.entry("SOLUSDT", "15m", now)  # 挤掉最久没用的 BTCUSDT 1h
    assert book.entry("BTCUSDT", "15m", now) is first and len(book) == 3
    assert K.SupplementBook().capacity == 256  # 第二轮评审之后由 32 加到 256


def test_the_kernel_facts_this_fix_relies_on_are_still_in_the_kernel_source():
    """只读内核源码的文字（不导入）：这些数变了，控制台这边的常量要跟着改。"""
    routes = (WEBUI / "dmr_kernel" / "api" / "routes_read.py").read_text(encoding="utf-8")
    assert 'CANDLE_TIMEFRAMES = {"15m": 12, "1h": 6}' in routes and K.DMR_WINDOW == {"15m": 12, "1h": 6}
    assert re.search(r"^DEFAULT_CANDLES = 200$", routes, re.M) and K.DEFAULT_LIMIT == 200
    assert re.search(r"^MAX_CANDLES = 1000$", routes, re.M) and K.MORE_LIMIT == 1000
    assert "if service is not None and len(bars) < limit:" in routes  # 不足才补
    assert "service.fetch_closed(symbol, timeframe, min(limit, 99))" in routes and K.KERNEL_FETCH_BARS == 99 - 1
    candles = (WEBUI / "dmr_kernel" / "marketdata" / "candles.py").read_text(encoding="utf-8")
    assert "cache_bars: int = 500" in candles and 500 < K.MORE_LIMIT  # 加大请求要的比内核存的多
    scheduler = (WEBUI / "dmr_kernel" / "core" / "scheduler.py").read_text(encoding="utf-8")
    assert "CandleService(adapter, ledger, bus, clock, server_clock, config_get=cfg)" in scheduler  # 装配处没有另给 cache_bars
    configdefs = (WEBUI / "dmr_kernel" / "core" / "configdefs.py").read_text(encoding="utf-8")
    assert re.search(r'ConfigDef\("kline_delay_s", .*"int", 3, min=0, max=60', configdefs)  # 最大 60 秒 < 90 秒的宽限
    assert K.PERIOD_MS == {"15m": 900_000, "1h": 3_600_000}


# ------------------------------------------------------------------ 控制器：数请求

def make(model, *, clock: ManualClock, book: K.SupplementBook | None = None, browser: str = "b1"):
    api = FakeKernelClient()
    api.set("candles", model)
    session = ConsoleSession(browser_id=browser, token=GOOD_TOKEN, operator="admin", session_id=f"sess-{browser}",
                             idle_timeout_min=30, opened_ms=clock.now_ms(), last_seen_ms=clock.now_ms())
    return LiveController(api, session, clock, tz=UTC7, supplements=book), api


async def poll(clock: ManualClock, seconds: int, *controllers: LiveController, check=None) -> None:
    """模拟页面的定时轮询：每 5 秒一次，与 ``pages/kline.py::poll`` 相同的调用（``max_age_s`` = 轮询间隔的 0.8 倍）。"""
    for _ in range(seconds // 5):
        clock.advance(5)
        for controller in controllers:
            await controller.refresh_candles_if_due(max_age_s=4.0)
            if check is not None:
                check(controller)


def never_behind(clock: ManualClock):
    def check(controller: LiveController) -> None:
        assert not K.behind(K.last_open(controller.candles), controller.candles_tf, clock.now_ms())
        assert is_contiguous(opens(controller.candles))
    return check


async def test_a_healthy_series_never_causes_a_larger_request():
    for delay_ms in (3_000, 80_000):  # 默认的取数延迟；调到上限 60 秒再加 20 秒就绪时限
        clock = ManualClock()
        model = KernelModel(clock, ledger=span(NEWEST - 299 * STEP, 300), monitored=True, delay_ms=delay_ms)
        controller, _ = make(model, clock=clock)
        await controller.refresh_candles()
        await poll(clock, 2 * 3600, controller, check=never_behind(clock))  # 两小时，收盘 8 根
        assert model.more() == [] and len(model.plain()) == 1 + 2 * 3600 // 5
        assert controller.candles == response(model.bars(200)) and len(opens(controller.candles)) == 200  # 内核的回答原样
        assert opens(controller.candles)[-1] == newest_closed(clock.now_ms()) and controller.candles_tf == "15m"
        assert all(query == {"symbol": "BTCUSDT", "tf": "15m", "limit": 200} for _, query in model.requests)


async def test_a_stale_series_gets_exactly_one_larger_request_per_closed_bar():
    clock = ManualClock()
    model = KernelModel(clock, ledger=stale_ledger())
    controller, api = make(model, clock=clock)
    assert opens(response(model.bars(200)))[-1] == NEWEST - 4 * 86_400_000  # 基础请求：四天前的 200 根，中间有洞
    assert not is_contiguous(opens(response(model.bars(200))))
    await controller.refresh_candles()
    assert model.more() == [START_MS] and [q for _, q in model.requests] == [QUERY, {**QUERY, "limit": 1000}]
    assert opens(controller.candles) == span(NEWEST - 97 * STEP, 98)  # 最新的连续一段
    assert [v for _, v in controller.candles["dmr"]][:13] == [None] * 12 + [float(300 + 12)]
    assert "candles" not in controller.errors and controller.loaded("candles") and controller.versions["candles"] == 1
    version = controller.versions["candles"]
    await poll(clock, 60, controller, check=never_behind(clock))
    assert model.more() == [START_MS] and controller.versions["candles"] == version  # 同一根 K 线里：不再要，数据也没变
    await poll(clock, 2700, controller, check=never_behind(clock))  # 46 分钟里收盘 3 根：+400、+1300、+2200 秒
    gaps = [b - a for a, b in zip(model.more(), model.more()[1:])]
    assert len(model.more()) == 4 and gaps == [490_000, 900_000, 900_000]  # 每根收盘 90 秒后一次
    assert opens(controller.candles)[-1] == newest_closed(clock.now_ms()) and len(opens(controller.candles)) == 98
    assert len(model.plain()) == 1 + 2760 // 5 and not controller.link.status.lost
    assert all(query["limit"] in (200, 1000) and query["symbol"] == "BTCUSDT" for _, query in model.requests)
    assert not api.posts and not api.puts  # 只读：没有任何改状态的请求


async def test_a_failing_larger_request_is_retried_with_backoff_and_does_not_mark_the_kernel_lost(caplog):
    for failure in (KernelError(503, "unavailable", "行情暂时读不到"), lost("timeout"), RuntimeError("boom")):
        clock = ManualClock()
        model = KernelModel(clock, ledger=stale_ledger())
        model.fail_more = failure
        controller, _ = make(model, clock=clock)
        await controller.refresh_candles()
        await poll(clock, 1200, controller)  # 20 分钟
        gaps = [b - a for a, b in zip(model.more(), model.more()[1:])]
        assert gaps == [60_000, 120_000, 240_000, 300_000, 300_000], failure  # 第 7 次要等到 +1320 秒
        assert not controller.link.status.lost and "candles" not in controller.errors  # 基础请求是成功的：内核活着
        assert opens(controller.candles) == stale_ledger()[120:] and is_contiguous(opens(controller.candles))  # 手上最好的一段
        assert K.behind(K.last_open(controller.candles), controller.candles_tf, clock.now_ms())  # 页面据此提示
        model.fail_more = None  # 恢复之后：下一次到期就补上，之后回到每根一次
        await poll(clock, 600, controller)
        assert len(model.more()) == 7 and model.more()[-1] - model.more()[-2] == 300_000
        assert opens(controller.candles)[-1] == newest_closed(clock.now_ms())
        await poll(clock, 1800, controller, check=never_behind(clock))
        assert len(model.more()) == 9
    assert GOOD_TOKEN not in caplog.text and "K 线" in caplog.text  # 失败记了日志，日志里没有令牌


async def test_a_kernel_that_cannot_supplement_is_asked_with_the_same_backoff():
    """交易所出错、对时失败：加大请求照常回来，但还是旧的。算没补到，同样退避。"""
    clock = ManualClock()
    model = KernelModel(clock, ledger=stale_ledger(), exchange=False)
    controller, _ = make(model, clock=clock)
    await controller.refresh_candles()
    await poll(clock, 3600, controller)
    gaps = [b - a for a, b in zip(model.more(), model.more()[1:])]
    assert gaps == [60_000, 120_000, 240_000] + [300_000] * 10 and min(gaps) >= K.RETRY_MS
    assert opens(controller.candles) == stale_ledger()[120:] and is_contiguous(opens(controller.candles))
    assert [v for _, v in controller.candles["dmr"]][:13] == [None] * 12 + [float(20 + 12)]  # 基础请求里它排第 20 根起
    assert K.behind(K.last_open(controller.candles), controller.candles_tf, clock.now_ms())


async def test_a_series_shorter_than_the_limit_is_trimmed_without_any_larger_request():
    """账本里不足 200 根：内核每次都自己向交易所补，回来的是「旧的一段 + 洞 + 新的一段」。只裁，不加大。"""
    clock = ManualClock()
    model = KernelModel(clock, ledger=stale_ledger()[-150:])
    controller, _ = make(model, clock=clock)
    await controller.refresh_candles()
    await poll(clock, 1800, controller, check=never_behind(clock))
    assert model.more() == [] and len(opens(controller.candles)) == 98
    assert opens(controller.candles)[-1] == newest_closed(clock.now_ms())
    assert [v for _, v in controller.candles["dmr"]][:12] == [None] * 12
    # 内核连这个也补不了：停在旧的一段，仍然不加大（再要一次也是同样的结果）
    model.exchange = False
    await poll(clock, 600, controller)
    assert model.more() == [] and opens(controller.candles) == stale_ledger()[-150:]


async def test_a_remonitored_symbol_with_a_hole_gets_one_larger_request_per_bar_and_live_stops():
    clock = ManualClock()
    model = KernelModel(clock, ledger=stale_ledger() + span(NEWEST - 2 * STEP, 3), monitored=True)
    controller, _ = make(model, clock=clock)
    await controller.refresh_candles()
    assert model.more() == [START_MS] and opens(controller.candles) == span(NEWEST - 97 * STEP, 98)
    stop = {"position_id": 5, "price": "99", "from_ms": clock.now_ms(), "to_ms": None}
    model.stops.append(stop)  # 持仓的止损此刻挪了：下一次轮询就要看到，不用等下一根 K 线
    await poll(clock, 10, controller)
    assert controller.candles["stops"] == [stop] and model.more() == [START_MS]
    lengths = []
    await poll(clock, 1490, controller, check=lambda c: lengths.append(len(opens(c.candles))))
    # 账本里新的一根在收盘后 3 秒出现，控制台紧接着的那次轮询就再要一次：+405、+1305 秒
    assert [at - START_MS for at in model.more()] == [0, 405_000, 1_305_000]
    assert min(lengths) >= 98 and opens(controller.candles)[-1] == newest_closed(clock.now_ms())  # 图表没有缩成 3 根
    assert is_contiguous(opens(controller.candles)) and controller.candles["stops"] == [stop]
    # 连续的一段自己长到 98 根之后：加大也不会更长，不再要；洞之前的照旧不画
    clock2 = ManualClock()
    model2 = KernelModel(clock2, ledger=stale_ledger() + span(NEWEST - 97 * STEP, 98), monitored=True)
    controller2, _ = make(model2, clock=clock2)
    await controller2.refresh_candles()
    await poll(clock2, 1800, controller2, check=never_behind(clock2))
    assert model2.more() == [] and len(opens(controller2.candles)) == 100 and is_contiguous(opens(controller2.candles))


async def test_browser_sessions_of_one_console_share_the_budget():
    from dmr_console.service import ConsoleService
    from dmr_console.session import SessionStore

    clock = ManualClock()
    model = KernelModel(clock, ledger=stale_ledger())
    api = FakeKernelClient()
    api.set("candles", model)
    service = ConsoleService(api=api, clock=clock, sessions=SessionStore(clock), tz=UTC7)
    for browser in ("b1", "b2", "b3"):
        assert (await service.login(browser, "admin", "pw-admin")).ok
    controllers = [service.controller_for(browser) for browser in ("b1", "b2", "b3")]
    assert len({id(c) for c in controllers}) == 3
    for controller in controllers:
        await controller.refresh_candles()
    await poll(clock, 2760, *controllers, check=never_behind(clock))
    assert len(model.more()) == 4 and len(model.plain()) == 3 * (1 + 2760 // 5)  # 三个会话合起来仍是每根一次
    assert all(opens(c.candles) == opens(controllers[0].candles) for c in controllers)
    assert opens(controllers[0].candles)[-1] == newest_closed(clock.now_ms())
    await service.aclose()
    # 各自一份台账（没有共用）时是三倍：说明上面的 4 次确实来自共用
    lone = KernelModel(clock, ledger=stale_ledger())
    for browser in ("x1", "x2", "x3"):
        await make(lone, clock=clock, browser=browser)[0].refresh_candles()
    assert len(lone.more()) == 3


async def test_switching_symbols_and_timeframes_keeps_one_budget_per_pair():
    clock = ManualClock()
    hour_newest = newest_closed(START_MS, HOUR)
    models = {("BTCUSDT", "15m"): KernelModel(clock, ledger=stale_ledger()),
              ("ETHUSDT", "15m"): KernelModel(clock, ledger=stale_ledger()),
              ("BTCUSDT", "1h"): KernelModel(clock, tf="1h", ledger=span(hour_newest - 400 * HOUR, 300, HOUR)),
              ("SOLUSDT", "15m"): KernelModel(clock, ledger=span(NEWEST - 299 * STEP, 300), monitored=True)}
    controller, _ = make(lambda token, **query: models[(query["symbol"], query["tf"])](token, **query), clock=clock)
    order = [("BTCUSDT", "15m"), ("ETHUSDT", "15m"), ("BTCUSDT", "1h"), ("SOLUSDT", "15m")]
    for _ in range(5):  # 来回切 5 轮，每次切换后轮询 10 秒：都在同一根 K 线里
        for symbol, tf in order:
            await controller.refresh_candles({"symbol": symbol, "tf": tf, "limit": 200})
            assert controller.candles_query["symbol"] == symbol and controller.candles_tf == tf
            await poll(clock, 10, controller)
            step = HOUR if tf == "1h" else STEP
            assert opens(controller.candles)[-1] == newest_closed(clock.now_ms(), step) and is_contiguous(opens(controller.candles), step)
    assert [len(models[key].more()) for key in order] == [1, 1, 1, 0]
    assert [v for _, v in controller.candles["dmr"]][:12] != [None] * 12  # SOLUSDT 是健康的：原样
    await controller.refresh_candles({"symbol": "BTCUSDT", "tf": "1h", "limit": 200})
    assert [v for _, v in controller.candles["dmr"]][:7] == [None] * 6 + [float(300 + 6)]  # 1h：前 6 根为空


async def test_the_timeframe_of_the_stored_candles_follows_the_data_not_the_last_query():
    clock = ManualClock()
    api = FakeKernelClient()
    session = ConsoleSession(browser_id="b1", token=GOOD_TOKEN, operator="admin", session_id="sess-1", idle_timeout_min=30,
                             opened_ms=clock.now_ms(), last_seen_ms=clock.now_ms())
    controller = LiveController(api, session, clock, tz=UTC7)
    assert controller.candles_tf is None
    await controller.refresh_candles()
    assert controller.candles_tf == "15m" and controller.candles == make_candles()  # 既有样例（6 根）：原样入库
    assert [kwargs for name, _, kwargs in api.calls if name == "candles"] == [{"symbol": "BTCUSDT", "tf": "15m", "limit": 200}]
    api.set("candles", KernelError(422, "invalid", "不支持的周期"))
    await controller.refresh_candles({"symbol": "BTCUSDT", "tf": "1h"})
    assert controller.errors["candles"] == "不支持的周期" and controller.candles_tf == "15m"  # 手上还是 15m 的数据
    api.set("candles", lost("timeout"))  # 基础请求失败：与以前一样判失联，不发加大请求
    await controller.refresh_candles()
    assert controller.link.status.lost and len([1 for name, _, _ in api.calls if name == "candles"]) == 3


# ================================================================== 评审之后补的（evidence/V3/KLINE-FIX/review-findings.json）

def run_of(times) -> dict:
    """台账里存的样子：内核回答里最新的连续一段，只有 K 线与 DMR。"""
    kept = K.contiguous(response(times), "15m")
    return {"candles": kept["candles"], "dmr": kept["dmr"]}


def holed_ledger(back: int, *, missing: int = 5, count: int = 300) -> list[int]:
    """监控中的合约：账本一直到最新一根都有，只是倒数第 ``back`` 根之前缺了 ``missing`` 根。"""
    times = span(NEWEST - (count - 1) * STEP, count)
    return times[:count - back - missing] + times[count - back:]


# ------------------------------------------------------------------ 纯逻辑

def test_compose_never_raises_on_odd_open_times_or_a_ledger_run_without_bars():
    odd = {"candles": [[-5, 1.0, 2.0, 0.5, 1.5, 1]], "dmr": [[-5, None]], "trades": [], "stops": []}
    for extra in ({"candles": [], "dmr": []}, {"candles": [None, [1]], "dmr": 5}, {}, {"candles": [[-9, 1.0, 2.0, 0.5, 1.5]]}):
        assert K.compose(odd, extra, "15m", 200) is odd
    assert opens(K.compose({"candles": []}, odd, "15m", 200)) == [-5]
    for limit in (0, -3, None, True, "x"):  # 根数不像话：不裁根数，也不出错
        assert K.compose(odd, {"candles": []}, "15m", limit) is odd


def test_compose_joins_the_new_bars_of_the_base_onto_the_ledger_run_they_directly_continue():
    """台账里那一段比基础请求旧（新的一根刚收盘、加大请求还没到或没成功），而基础请求的连续段正好接在它后面：
    手上的那一段留着，后面接上基础请求里更新的几根，不缩成洞后面的那几根。"""
    fresh = span(NEWEST - 97 * STEP, 98)
    extra = run_of(stale_ledger() + fresh)
    old = span(NEWEST - 500 * STEP, 197)
    gone = {"position_id": 1, "open_ms": old[3], "close_ms": fresh[1] - 1, "open_price": 1, "close_price": 2}
    kept = {"position_id": 2, "open_ms": old[9], "close_ms": fresh[1], "open_price": 1, "close_price": 2}
    stops = [{"position_id": 1, "price": "9", "from_ms": old[3], "to_ms": fresh[1] - 1},
             {"position_id": 2, "price": "8", "from_ms": old[9], "to_ms": None}]
    base = response(old + span(NEWEST - STEP, 3), trades=[gone, kept], stops=stops)  # 洞后面 3 根，最后一根是刚收盘的
    view = K.compose(base, extra, "15m", 200)
    # 根数不超过手上那一段原有的 98 根：窗口往前滑一根，与下一次加大请求成功后会得到的一样
    assert opens(view) == fresh[1:] + [NEWEST + STEP] and is_contiguous(opens(view))
    assert view["candles"][:97] == extra["candles"][1:] and view["candles"][97] == base["candles"][-1]
    # 接上的那一根在基础请求的连续段里排第 3：内核给它算的 DMR 用到了洞之前的 K 线 → 空；手上那一段的 DMR 原样
    assert view["dmr"] == extra["dmr"][1:] + [[NEWEST + STEP, None]]
    assert view["trades"] == [kept] and view["stops"] == stops[1:]  # 成交、止损段取 base 的，按所示首根（fresh[1]）裁剪
    assert base["dmr"][-1] == [NEWEST + STEP, 199.0] and len(extra["candles"]) == 98  # 入参没被改
    # 基础请求的连续段够长（接上的那根前面有 12 根以上连续的）：它的 DMR 是真的，照用
    long_base = response(span(NEWEST - 500 * STEP, 150) + span(NEWEST - 48 * STEP, 50))
    view = K.compose(long_base, extra, "15m", 200)
    assert opens(view) == fresh[1:] + [NEWEST + STEP] and view["dmr"] == extra["dmr"][1:] + [[NEWEST + STEP, 199.0]]
    # 手上那一段比基础请求的连续段还短（少见）：不接，就用基础请求的
    assert K.compose(long_base, run_of(span(NEWEST - 60 * STEP, 30)), "15m", 200) == K.contiguous(long_base, "15m", 200)
    # 接上之后超出要的根数：留最新的
    assert opens(K.compose(base, extra, "15m", 50)) == fresh[-49:] + [NEWEST + STEP]
    # 手上那一段很长（加大请求把洞补上了）：接上之后仍是要的根数，最新一根在里面
    filled = run_of(span(NEWEST - 299 * STEP, 300))
    view = K.compose(base, filled, "15m", 200)
    assert opens(view) == span(NEWEST - 198 * STEP, 200) and view["dmr"][-1] == [NEWEST + STEP, None] and view["dmr"][-2][1] == 299.0
    # 接不上的不接：中间隔着洞、差一毫秒没对齐
    for start in (NEWEST + 2 * STEP, NEWEST - STEP + 1):
        apart = response(old + span(start, 3))
        assert opens(K.compose(apart, extra, "15m", 200)) == span(start, 3)
    # 基础请求自己就有要的根数：原样（内核的回答一个字不改）
    full = response(span(NEWEST - 198 * STEP, 200))
    assert K.compose(full, extra, "15m", 200) is full


def test_gap_note_says_when_older_candles_were_left_out_and_when_fetching_more_failed():
    assert (K.GAP, K.GAP_RETRY) == ("gap", "retry")
    fresh = span(NEWEST - 97 * STEP, 98)
    stale = response(stale_ledger()[-200:])  # 旧的 20 根 + 洞 + 旧的 180 根
    view = K.contiguous(stale, "15m", 200)
    assert len(opens(view)) == 180 and K.gap_note(stale, view, 200) == K.GAP
    assert K.gap_note(stale, view, 200, failed=True) == K.GAP  # 已有 98 根以上：没补到也只是「更早的没画」
    holed = response(span(NEWEST - 500 * STEP, 197) + fresh[-3:])
    short = K.contiguous(holed, "15m", 200)
    assert K.gap_note(holed, short, 200) == K.GAP and K.gap_note(holed, short, 200, failed=True) == K.GAP_RETRY
    supplemented = K.compose(holed, run_of(stale_ledger() + fresh), "15m", 200)
    assert len(opens(supplemented)) == 98 and K.gap_note(holed, supplemented, 200, failed=True) == K.GAP
    nearly = K.compose(holed, run_of(stale_ledger() + fresh[1:]), "15m", 200)
    assert len(opens(nearly)) == 97 and K.gap_note(holed, nearly, 200, failed=True) == K.GAP_RETRY
    # 没有被略去的：健康的、内核本来就只有这些、够数（更早的只是超出了要的根数）、没有 K 线
    healthy = response(span(NEWEST - 199 * STEP, 200))
    assert K.gap_note(healthy, K.contiguous(healthy, "15m", 200), 200, failed=True) is None
    only = response(fresh)
    assert K.gap_note(only, K.contiguous(only, "15m", 200), 200, failed=True) is None
    long = response(span(NEWEST - 299 * STEP, 300))
    assert K.gap_note(long, K.contiguous(long, "15m", 200), 200) is None
    filled = K.compose(holed, run_of(span(NEWEST - 299 * STEP, 300)), "15m", 200)
    assert len(opens(filled)) == 200 and K.gap_note(holed, filled, 200, failed=True) is None
    for junk in (None, {}, [], "x", {"candles": "x"}, {"candles": []}):
        assert K.gap_note(junk, view, 200) is None and K.gap_note(stale, junk, 200, failed=True) is None
    assert K.gap_note(stale, view, None) == K.GAP and K.gap_note(stale, view, "x") == K.GAP  # 根数不像话：只看有没有更早的


def test_reserving_holds_the_next_request_back_for_a_minute_whatever_happens_to_this_one():
    now = START_MS
    entry = K.Supplement("15m")
    assert entry.should_ask(None, now)
    entry.reserve(now)  # 马上要发了：先占位
    assert not entry.should_ask(None, now) and not entry.should_ask(NEWEST, now + K.RETRY_MS - 1)
    assert entry.should_ask(None, now + K.RETRY_MS) and entry.failures == 0 and entry.data is None
    entry.took(response(span(NEWEST - 97 * STEP, 98)), now + 500)  # 正常回来：由结果决定下一次
    assert entry.not_before_ms == now + 500 + K.RETRY_MS and entry.failures == 0


def test_the_book_never_forgets_a_pair_that_is_still_waiting():
    now = START_MS
    book = K.SupplementBook(capacity=2)
    a = book.entry("AUSDT", "15m", now)
    a.reserve(now)  # 请求在途
    b = book.entry("BUSDT", "15m", now)
    b.failed(now)  # 退避中
    c = book.entry("CUSDT", "15m", now)  # 超出容量，但 A、B 都还在等：一个也不丢（丢了就忘了等待，下一次轮询又会发）
    assert len(book) == 3 and book.entry(" ausdt ", "15m", now) is a and book.entry("BUSDT", "15m", now) is b
    assert book.entry("CUSDT", "15m", now) is c and len(book) == 3  # 最近用过的先后：A、B、C
    later = now + K.RETRY_MS
    d = book.entry("DUSDT", "15m", later)  # A、B 的等待到期了：从最久没用的丢起，丢到容量以内
    assert len(book) == 2 and book.entry("CUSDT", "15m", later) is c and book.entry("DUSDT", "15m", later) is d and len(book) == 2
    d.reserve(later)
    assert book.entry("CUSDT", "15m", later) is c  # 最近用过的先后：D、C
    assert book.entry("AUSDT", "15m", later) is not a  # A 确实被丢了：再要就是新的一份
    assert len(book) == 2 and book.entry("DUSDT", "15m", later) is d  # 新建 A 时丢的是等待已到期的 C，不是更久没用、还在等的 D


# ------------------------------------------------------------------ 控制器：请求预算守得住

async def test_a_cancelled_larger_request_is_not_sent_again_within_a_minute():
    """关页面时 NiceGUI 会取消正在跑的定时回调；取消落在加大请求在途时，内核多半已经向交易所要过了，马上重开页面不能再发。"""
    clock = ManualClock()
    model = KernelModel(clock, ledger=stale_ledger())
    started = asyncio.Event()

    async def hanging(token, **query):
        if query.get("limit") == MORE:
            model.requests.append((clock.now_ms(), dict(query)))
            started.set()
            await asyncio.Event().wait()  # 一直不回来，直到被取消
        return model(token, **query)

    book = K.SupplementBook()
    controller, api = make(hanging, clock=clock, book=book)
    task = asyncio.ensure_future(controller.refresh_candles())
    await started.wait()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled() and len(model.more()) == 1 and book.entry("BTCUSDT", "15m", clock.now_ms()).failures == 0
    api.set("candles", model)
    reopened, _ = make(model, clock=clock, book=book, browser="b2")  # 同一台控制台上马上重开页面（或另一个会话）
    await reopened.refresh_candles()
    await poll(clock, 55, controller, reopened)
    assert len(model.more()) == 1 and len(model.plain()) == 2 + 2 * 11
    await poll(clock, 5, controller, reopened)  # 满 60 秒：再要一次，补上
    assert len(model.more()) == 2 and model.more()[1] - model.more()[0] == K.RETRY_MS
    assert opens(controller.candles) == opens(reopened.candles) == span(NEWEST - 97 * STEP, 98)


async def test_an_error_while_processing_the_larger_answer_does_not_turn_into_a_request_on_every_poll(monkeypatch, caplog):
    clock = ManualClock()
    model = KernelModel(clock, ledger=stale_ledger())
    controller, _ = make(model, clock=clock)

    def boom(self, data, now_ms):
        raise RuntimeError("boom")

    monkeypatch.setattr(K.Supplement, "took", boom)
    await controller.refresh_candles()
    await poll(clock, 600, controller)
    assert [at - START_MS for at in model.more()] == [0, 60_000, 180_000, 420_000]  # 与请求失败同样退避
    assert "candles" not in controller.errors and not controller.link.status.lost
    assert opens(controller.candles) == stale_ledger()[120:]  # 手上最好的一段照画
    assert "RuntimeError" in caplog.text and GOOD_TOKEN not in caplog.text


async def test_more_pairs_than_the_book_holds_still_get_one_larger_request_per_closed_bar_each():
    clock = ManualClock()
    book = K.SupplementBook(capacity=3)
    symbols = [f"S{i}USDT" for i in range(5)]
    models = {symbol: KernelModel(clock, ledger=stale_ledger()) for symbol in symbols}

    def answer(token, **query):
        return models[query["symbol"]](token, **query)

    controllers = [make(answer, clock=clock, book=book, browser=f"b{i}")[0] for i in range(5)]  # 5 个会话各看一个陈旧合约
    for symbol, controller in zip(symbols, controllers):
        await controller.refresh_candles({**QUERY, "symbol": symbol})
    await poll(clock, 480, *controllers, check=never_behind(clock))  # 同一根 K 线里
    assert [len(models[symbol].more()) for symbol in symbols] == [1] * 5
    await poll(clock, 900, *controllers, check=never_behind(clock))  # 又收盘一根
    assert [len(models[symbol].more()) for symbol in symbols] == [2] * 5
    # 一个会话在 5 个陈旧合约之间来回切，每秒一个
    clock = ManualClock()
    book = K.SupplementBook(capacity=3)
    models = {symbol: KernelModel(clock, ledger=stale_ledger()) for symbol in symbols}
    controller, _ = make(answer, clock=clock, book=book)
    for _ in range(20):
        for symbol in symbols:
            clock.advance(1)
            await controller.refresh_candles({**QUERY, "symbol": symbol})
            assert opens(controller.candles) == span(NEWEST - 97 * STEP, 98) and controller.candles_symbol == symbol
    assert [len(models[symbol].more()) for symbol in symbols] == [1] * 5


async def test_after_a_long_outage_fresh_candles_are_back_within_five_minutes_on_both_timeframes():
    for tf, step in (("15m", STEP), ("1h", HOUR)):
        clock = ManualClock()
        newest = newest_closed(START_MS, step)
        model = KernelModel(clock, tf=tf, ledger=span(newest - 400 * step, 300, step))  # 四天多以前的 300 根
        model.fail_more = lost("timeout")
        controller, _ = make(model, clock=clock)
        await controller.refresh_candles({"symbol": "BTCUSDT", "tf": tf, "limit": 200})
        await poll(clock, 4 * 3600, controller)  # 加大请求连着失败 4 小时
        gaps = [b - a for a, b in zip(model.more(), model.more()[1:])]
        assert gaps[:4] == [60_000, 120_000, 240_000, 300_000] and set(gaps[3:]) == {300_000}, tf
        assert K.behind(K.last_open(controller.candles), controller.candles_tf, clock.now_ms())
        model.fail_more = None  # 恢复
        await poll(clock, 300, controller)
        assert opens(controller.candles)[-1] == newest_closed(clock.now_ms(), step) and len(opens(controller.candles)) == 98, tf
        assert not K.behind(K.last_open(controller.candles), controller.candles_tf, clock.now_ms())


# ------------------------------------------------------------------ 控制器：新的一根到了、加大请求还没到或没成功

async def test_a_failed_larger_request_after_a_bar_close_keeps_the_bars_on_hand_and_adds_the_new_one():
    clock = ManualClock()
    model = KernelModel(clock, ledger=holed_ledger(10), monitored=True)  # 洞后面只有 10 根
    controller, _ = make(model, clock=clock)
    await controller.refresh_candles()
    assert len(opens(controller.candles)) == 200 and controller.candles_gap is None  # 加大请求把洞补上了
    assert all(value is not None for _, value in controller.candles["dmr"])
    model.fail_more = lost("timeout")
    seen = []

    def check(c: LiveController) -> None:
        seen.append(len(opens(c.candles)))
        assert is_contiguous(opens(c.candles)) and opens(c.candles)[-1] == newest_closed(clock.now_ms() - 5_000)

    await poll(clock, 460, controller, check=check)  # 新的一根在 +403 秒入账，+405 秒的加大请求失败
    assert set(seen) == {200} and [at - START_MS for at in model.more()] == [0, 405_000]
    assert opens(controller.candles)[-1] == NEWEST + STEP and controller.candles_gap is None
    values = [value for _, value in controller.candles["dmr"]]
    assert values[-1] is None and all(value is not None for value in values[:-1])  # 只有接上的那一根没有 DMR
    assert not controller.link.status.lost and "candles" not in controller.errors
    model.fail_more = None
    await poll(clock, 5, controller, check=check)  # +465 秒：重试成功，DMR 补齐
    assert [at - START_MS for at in model.more()] == [0, 405_000, 465_000] and set(seen) == {200}
    assert all(value is not None for _, value in controller.candles["dmr"])


async def test_a_bar_landing_within_a_minute_of_the_last_larger_request_does_not_shrink_the_chart():
    """重新监控、账本里新旧之间有洞的合约：在下一根 K 线入账前不到 60 秒打开页面。新的一根到了，而上一次加大请求还不满 60 秒。"""
    clock = ManualClock()
    clock.advance((STEP - clock.now_ms() % STEP) / 1000 - 30)  # 下一根收盘前 30 秒
    newest = newest_closed(clock.now_ms())
    model = KernelModel(clock, ledger=stale_ledger() + span(newest - 2 * STEP, 3), monitored=True)
    controller, _ = make(model, clock=clock)
    opened = clock.now_ms()
    await controller.refresh_candles()
    seen = [len(opens(controller.candles))]
    await poll(clock, 200, controller, check=lambda c: seen.append(len(opens(c.candles))))
    assert set(seen) == {98}, seen
    assert [at - opened for at in model.more()] == [0, 60_000]  # 仍是每根一次，两次之间至少 60 秒
    assert opens(controller.candles)[-1] == newest + STEP and is_contiguous(opens(controller.candles))


async def test_a_hole_leaving_the_kernels_fetch_window_shrinks_the_chart_once_to_98_bars_and_says_why():
    """监控中的合约，账本在最新 98 根以内有个 5 根的小洞。内核向交易所补的最新 98 根盖得住这个洞时，加大请求给出完整的连续
    K 线（画 200 根）；洞滑出这 98 根之后内核补不上了，只剩洞后面的一段：图表变成 98 根（只这一次，之后不再变短），同时说明
    更早的没有画出。这是内核一次只补 98 根决定的，控制台不改内核，如实显示。"""
    clock = ManualClock()
    model = KernelModel(clock, ledger=holed_ledger(92), monitored=True)  # 洞后面 92 根
    controller, _ = make(model, clock=clock)
    await controller.refresh_candles()
    seen = [(len(opens(controller.candles)), controller.candles_gap)]

    def check(c: LiveController) -> None:
        if seen[-1] != (len(opens(c.candles)), c.candles_gap):
            seen.append((len(opens(c.candles)), c.candles_gap))
        assert is_contiguous(opens(c.candles)) and not K.behind(K.last_open(c.candles), c.candles_tf, clock.now_ms())

    await poll(clock, 8 * 900, controller, check=check)  # 收盘 8 根：洞后面那一段 92 → 100 根
    assert seen == [(200, None), (98, K.GAP), (99, K.GAP), (100, K.GAP)]
    assert opens(controller.candles)[-1] == newest_closed(clock.now_ms())
    # 洞后面那一段不到 98 根时每收盘一根要一次（92…97 根：6 次），满 98 根之后不再要
    assert [at - START_MS for at in model.more()] == [0] + [405_000 + i * 900_000 for i in range(5)]


async def test_the_controller_says_when_older_candles_were_left_out_and_when_fetching_more_failed():
    clock = ManualClock()
    model = KernelModel(clock, ledger=stale_ledger() + span(NEWEST - 2 * STEP, 3), monitored=True)  # 刚重新开始监控
    model.fail_more = lost("timeout")
    controller, _ = make(model, clock=clock)
    assert controller.candles_gap is None and controller.candles_symbol is None
    await controller.refresh_candles()
    assert opens(controller.candles) == span(NEWEST - 2 * STEP, 3) and controller.candles_gap == K.GAP_RETRY
    assert (controller.candles_symbol, controller.candles_tf) == ("BTCUSDT", "15m")
    await poll(clock, 55, controller)
    assert controller.candles_gap == K.GAP_RETRY  # 退避期间照旧说着
    model.fail_more = None
    await poll(clock, 5, controller)
    assert len(opens(controller.candles)) == 98 and controller.candles_gap == K.GAP  # 补到了：只剩「更早的没有画出」
    healthy = KernelModel(clock, ledger=span(NEWEST - 299 * STEP, 300), monitored=True)
    other, _ = make(healthy, clock=clock, browser="b2")
    await other.refresh_candles({**QUERY, "symbol": "ETHUSDT"})
    assert other.candles_gap is None and other.candles_symbol == "ETHUSDT" and len(opens(other.candles)) == 200


# ------------------------------------------------------------------ 控制器：令牌失效、会话结束、并发

async def test_a_revoked_token_on_the_larger_request_ends_the_session_and_is_not_charged_to_the_shared_budget():
    clock = ManualClock()
    model = KernelModel(clock, ledger=stale_ledger())
    model.fail_more = KernelError(401, "unauthorized", "会话无效或已过期")  # 基础请求之后、加大请求之前令牌被撤销
    book = K.SupplementBook()
    controller, _ = make(model, clock=clock, book=book)
    await controller.refresh_candles()
    assert controller.session_invalid and len(model.more()) == 1
    entry = book.entry("BTCUSDT", "15m", clock.now_ms())
    assert entry.failures == 0 and entry.data is None  # 不是「没补到」：不记失败、不退避，不占大家的预算
    # 第二轮评审之后：不再退回到「马上可以再发」，而是隔 5 秒（一批令牌同时失效的会话不会排着队各发一次）；远短于占位的 60 秒
    assert K.REVOKED_HOLD_MS == 5_000 and entry.not_before_ms == clock.now_ms() + 5_000
    model.fail_more = None
    other, _ = make(model, clock=clock, book=book, browser="b2")  # 别的会话 5 秒后就能补
    await other.refresh_candles()
    assert len(model.more()) == 1 and opens(other.candles) == stale_ledger()[120:]
    clock.advance(5)
    await other.refresh_candles()
    assert len(model.more()) == 2 and opens(other.candles) == span(NEWEST - 97 * STEP, 98)
    await poll(clock, 600, controller)  # 失效的会话不再敲内核
    assert len(model.more()) == 2 and len(model.plain()) == 3


async def test_a_controller_closed_during_the_base_request_sends_no_larger_request():
    clock = ManualClock()
    model = KernelModel(clock, ledger=stale_ledger())
    holder: list[LiveController] = []

    def answer(token, **query):
        holder[0].close_nowait()  # 基础请求在途时会话结束（退出登录、过期）
        return model(token, **query)

    controller, _ = make(answer, clock=clock)
    holder.append(controller)
    await controller.refresh_candles()
    assert model.more() == [] and len(model.plain()) == 1 and controller.candles is None


async def test_sessions_polling_at_the_same_instant_send_one_larger_request_between_them():
    """真实的内核是异步的：几个会话的请求会交错。同一（合约, 周期）的那把锁让后到的等先到的做完、直接用它的结果。"""
    clock = ManualClock()
    model = KernelModel(clock, ledger=stale_ledger())

    async def slow(token, **query):
        await asyncio.sleep(0.01)
        return model(token, **query)

    book = K.SupplementBook()
    controllers = [make(slow, clock=clock, book=book, browser=f"b{i}")[0] for i in range(3)]
    await asyncio.gather(*(controller.refresh_candles() for controller in controllers))
    assert len(model.more()) == 1 and len(model.plain()) == 3
    assert all(opens(controller.candles) == span(NEWEST - 97 * STEP, 98) for controller in controllers)


# ================================================================== 第二轮独立评审之后补的（review-findings.json 的 round2）
#
# 内核的一个事实（dmr_kernel/api/routes_read.py::_closed_bars，只读）：它自己向交易所取数失败（超时、限流、合约不存在）时，
# ``GET /candles`` 照样回 200，只是只有账本里的那些——「没补上」的回答看起来与平常的回答一样。假内核里就是 ``exchange=False``。

async def until(condition) -> None:
    """让出事件循环，直到条件成立（用例里的假内核不真的等待，几轮就到）。"""
    for _ in range(1000):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError("等不到")


# ------------------------------------------------------------------ 纯逻辑：没补上的回答

def test_an_answer_that_was_not_supplemented_counts_as_a_failure_and_never_replaces_a_longer_run_on_hand():
    now = START_MS
    behind_hole = response(holed_ledger(10))  # 账本里的 295 根：洞后面只有 10 根
    whole = response(span(NEWEST - 299 * STEP, 300))  # 内核把洞补上了
    # 手上还没有：洞后面那几根先留着（总比没有好），但算没补到——60 秒后再试，页面给的是「没补到」的说明
    entry = K.Supplement("15m")
    entry.took(behind_hole, now)
    assert opens(entry.data) == span(NEWEST - 9 * STEP, 10) and entry.last_ms == NEWEST
    assert entry.failures == 1 and entry.not_before_ms == now + K.RETRY_MS
    # 留下的这几根是新的（不该补）、基础请求里也没有更新的：仍然要重试，因为这一次没补到
    assert not entry.should_ask(NEWEST, now + K.RETRY_MS - 1) and entry.should_ask(NEWEST, now + K.RETRY_MS)
    # 没补上的回答不比手上的短：换上（多了新的一根），仍算没补到
    entry.took(response(holed_ledger(10) + [NEWEST + STEP]), now)
    assert len(opens(entry.data)) == 11 and entry.last_ms == NEWEST + STEP and entry.failures == 2
    slid = response(span(NEWEST - 500 * STEP, 150) + span(NEWEST - 8 * STEP, 11))  # 一样长、更新：也换（只是不换掉更长的），也算没补到
    entry.took(slid, now)
    assert opens(entry.data) == span(NEWEST - 8 * STEP, 11) and entry.last_ms == NEWEST + 2 * STEP and entry.failures == 3
    # 补上了：换上，次数清零
    entry = K.Supplement("15m")
    entry.took(whole, now)
    held = entry.data
    assert len(opens(held)) == 200 and entry.last_ms == NEWEST and entry.failures == 0
    # 新的一根还没入账时内核没补上：回答与手上的一样新，却只有洞后面的 10 根 → 手上的不动，算没补到
    entry.took(behind_hole, now + 1)
    assert entry.data is held and entry.last_ms == NEWEST and entry.failures == 1 and entry.not_before_ms == now + 1 + K.RETRY_MS
    # 新的一根已经入账时内核没补上：回答比手上的新，但仍只有洞后面的 11 根 → 手上的仍然不动（接上由 compose 做），仍算没补到
    entry.took(response(holed_ledger(10) + [NEWEST + STEP]), now + 2)
    assert entry.data is held and entry.last_ms == NEWEST and entry.failures == 2
    assert entry.not_before_ms == now + 2 + 2 * K.RETRY_MS and entry.should_ask(NEWEST + STEP, entry.not_before_ms)
    # 正好差一根不到内核一次能补出的根数（97 根）：没补上；满 98 根：完整的回答
    old = span(NEWEST - 500 * STEP, 150)
    entry.took(response(old + span(NEWEST - 95 * STEP, 97)), now + 3)
    assert entry.data is held and entry.failures == 3
    # 完整的回答照旧处理：洞滑出内核补数范围之后只剩 98 根，比手上的 200 根短也换上（只这一次），算补到
    entry.took(response(old + span(NEWEST - 96 * STEP, 98)), now + 4)
    assert opens(entry.data) == span(NEWEST - 96 * STEP, 98) and entry.last_ms == NEWEST + STEP and entry.failures == 0
    assert entry.not_before_ms == now + 4 + K.RETRY_MS
    # 前面没有洞、只是短（内核本来就只有这些）：也是完整的回答
    entry = K.Supplement("15m")
    entry.took(whole, now)
    entry.took(response(span(NEWEST - 4 * STEP, 5)), now)
    assert len(opens(entry.data)) == 5 and entry.failures == 0
    # 画不出来的那根也是洞：它后面只有 9 根 → 没补上，手上的不动
    entry.took(whole, now)
    broken = response(span(NEWEST - 299 * STEP, 300))
    broken["candles"][290][2] = "x"
    entry.took(broken, now)
    assert len(opens(entry.data)) == 200 and entry.failures == 1


def test_the_ledger_keeps_at_most_the_newest_200_bars_of_a_run():
    now = START_MS
    assert K.DEFAULT_LIMIT == 200
    entry = K.Supplement("15m")
    times = span(NEWEST - 499 * STEP, 500)
    entry.took(response(times), now)  # 内核存的 500 根都连续
    assert opens(entry.data) == times[-200:] and entry.data["dmr"] == [[t, float(300 + i)] for i, t in enumerate(times[-200:])]
    assert entry.last_ms == NEWEST and entry.failures == 0
    # 接在洞后面的长段：被洞污染的前 12 根在留下的 200 根之外，留下的 DMR 都是真的
    older, newer = span(NEWEST - 900 * STEP, 50), span(NEWEST - 249 * STEP, 250)
    entry.took(response(older + newer), now)
    assert opens(entry.data) == newer[50:] and entry.data["dmr"] == [[t, float(100 + i)] for i, t in enumerate(newer[50:])]
    # 只留 200 根不改变画出来的东西：compose 最多用到要的根数
    base = response(span(NEWEST - 500 * STEP, 197) + span(NEWEST - STEP, 3))
    assert K.compose(base, entry.data, "15m", 200) == K.compose(base, run_of(older + newer), "15m", 200)
    assert len(opens(K.compose(base, entry.data, "15m", 200))) == 200
    # 短的照旧整段留着
    entry.took(response(stale_ledger() + span(NEWEST - 96 * STEP, 98)), now)
    assert opens(entry.data) == span(NEWEST - 96 * STEP, 98) and [v for _, v in entry.data["dmr"]][:13] == [None] * 12 + [312.0]


def test_compose_returns_the_base_view_when_its_run_is_exactly_as_long_as_the_run_on_hand():
    """接上只在基础请求的那一段比手上的短时才做。一样长（洞后面那一段自己长到了 98 根）：就用基础请求的，内核的回答照实画。"""
    held = run_of(stale_ledger() + span(NEWEST - 97 * STEP, 98))  # 手上：98 根，最新一根是 NEWEST
    base = response(span(NEWEST - 500 * STEP, 102) + span(NEWEST - 96 * STEP, 98))  # 基础请求：洞后面也是 98 根，新了一根
    view = K.compose(base, held, "15m", 200)
    assert view == K.contiguous(base, "15m", 200) and opens(view) == span(NEWEST - 96 * STEP, 98)
    assert [v for _, v in view["dmr"]][:13] == [None] * 12 + [float(102 + 12)]  # 是基础请求自己的 DMR，不是手上那一段的
    shorter = response(span(NEWEST - 500 * STEP, 103) + span(NEWEST - 95 * STEP, 97))  # 短一根：接上（对照）
    joined = K.compose(shorter, held, "15m", 200)
    assert opens(joined) == span(NEWEST - 96 * STEP, 98) and joined["dmr"][:97] == held["dmr"][1:]


# ------------------------------------------------------------------ 纯逻辑：时钟跳变、台账的界限

def test_a_wait_further_ahead_than_the_longest_backoff_is_a_clock_jump_and_does_not_hold_requests_back():
    now = START_MS
    entry = K.Supplement("15m")
    for _ in range(9):
        entry.failed(now)
    assert entry.not_before_ms == now + K.RETRY_CAP_MS and not entry.should_ask(NEWEST, now)  # 正好是最长的退避：照等
    assert entry.should_ask(NEWEST, now + K.RETRY_CAP_MS)
    jumped = now + 86_400_000  # 本机时钟往前跳了一天，其间记下一次失败
    entry.failed(jumped)
    assert entry.not_before_ms == jumped + K.RETRY_CAP_MS and not entry.should_ask(NEWEST, jumped)
    # 时钟回来了：等待远在最长退避之外，不可能是正常记下的——当它已经到期，不然要白等一天
    assert entry.should_ask(NEWEST, now + 1_000)
    entry.not_before_ms = now + K.RETRY_CAP_MS + 1
    assert entry.should_ask(NEWEST, now)
    entry.not_before_ms = now + K.RETRY_CAP_MS
    assert not entry.should_ask(NEWEST, now)
    # 台账也不把这样的条目当成「还在等待」一直留着
    book = K.SupplementBook(capacity=1)
    stuck = book.entry("AUSDT", "15m", jumped)
    stuck.failed(jumped)
    book.entry("BUSDT", "15m", now)
    assert len(book) == 1 and book.entry("AUSDT", "15m", now) is not stuck


def test_the_book_holds_256_pairs_keeps_runs_that_are_still_current_and_never_grows_past_the_hard_cap():
    assert K.BOOK_CAPACITY == 256 and K.BOOK_HARD_CAP == 1024
    assert K.SupplementBook().capacity == 256 and K.SupplementBook().hard_cap == 1024
    now = START_MS
    fresh = response(span(NEWEST - 97 * STEP, 98))
    book = K.SupplementBook(capacity=2, hard_cap=4)
    a, b = book.entry("AUSDT", "15m", now), book.entry("BUSDT", "15m", now)
    a.took(fresh, now)
    b.took(fresh, now)
    later = now + K.RETRY_MS  # A、B 的等待到期了，但手上的还是最新的（下一根还没收盘 90 秒）：丢了它，回来看时就得多发一次
    c = book.entry("CUSDT", "15m", later)
    assert len(book) == 3 and book.entry("AUSDT", "15m", later) is a and book.entry("BUSDT", "15m", later) is b
    d = book.entry("DUSDT", "15m", later)  # 超出容量：丢的是没有结果、也不在等待的 C
    assert len(book) == 3 and book.entry("AUSDT", "15m", later) is a and book.entry("BUSDT", "15m", later) is b
    assert book.entry("DUSDT", "15m", later) is d and book.entry("CUSDT", "15m", later) is not c  # 新建 C 时丢的是 D
    assert len(book) == 3
    due = NEWEST + 2 * STEP + K.DUE_GRACE_MS  # 下一根收盘 90 秒了：A、B 手上的该补了，不再占着位置
    e = book.entry("EUSDT", "15m", due)
    assert len(book) == 2 and book.entry("EUSDT", "15m", due) is e and book.entry("AUSDT", "15m", due) is not a
    # 硬上限：都还在等待（或都还是最新的）也不能无限多，超出就从最久没用的丢起
    book = K.SupplementBook(capacity=2, hard_cap=4)
    made = []
    for index in range(7):
        entry = book.entry(f"S{index}USDT", "15m", now)
        entry.reserve(now)  # 请求在途
        made.append(entry)
        assert len(book) == min(index + 1, 4)
    assert all(book.entry(f"S{index}USDT", "15m", now) is made[index] for index in (3, 4, 5, 6))
    assert book.entry("S0USDT", "15m", now) is not made[0] and len(book) == 4
    full = K.SupplementBook(capacity=2, hard_cap=4)
    for index in range(7):
        full.entry(f"S{index}USDT", "15m", now).took(fresh, now)  # 都是最新的
    assert len(full) == 4
    assert K.SupplementBook(capacity=8, hard_cap=3).hard_cap == 8  # 硬上限不会比容量小


# ------------------------------------------------------------------ 控制器：内核回答了，但没补上

async def test_an_unsupplemented_answer_around_a_bar_close_keeps_the_bars_on_hand():
    """监控中的合约，账本里有个洞、洞后面 10 根，图上已经是补全的 200 根。交易所读不到了（内核照样回 200，只给账本里的）：
    新的一根已经入账（内核自己的定时取数赶在故障之前）也好，还没入账（它也失败了）也好，图表都不能缩成洞后面的那几根。"""
    for landed in (True, False):
        clock = ManualClock()
        model = KernelModel(clock, ledger=holed_ledger(10), monitored=True)
        book = K.SupplementBook()
        controller, _ = make(model, clock=clock, book=book)
        await controller.refresh_candles()
        entry = book.entry("BTCUSDT", "15m", clock.now_ms())
        assert len(opens(controller.candles)) == 200 and controller.candles_gap is None and entry.failures == 0
        assert len(entry.data["candles"]) == len(entry.data["dmr"]) == K.DEFAULT_LIMIT  # 台账只留要画的 200 根（内核给了 300 根）
        model.exchange = False
        model.monitored = landed
        newest = NEWEST + STEP if landed else NEWEST
        seen = []

        def check(c: LiveController) -> None:
            seen.append(len(opens(c.candles)))
            values = [value for _, value in c.candles["dmr"]]
            assert is_contiguous(opens(c.candles)) and all(value is not None for value in values[:-1]), landed

        await poll(clock, 600, controller, check=check)
        assert set(seen) == {200}, (landed, sorted(set(seen)))
        assert opens(controller.candles)[-1] == newest and controller.candles_gap is None
        assert not controller.link.status.lost and "candles" not in controller.errors
        if landed:  # 新的一根 +403 秒入账：+405 秒要一次，没补上；60、120 秒后重试，仍没补上
            assert [at - START_MS for at in model.more()] == [0, 405_000, 465_000, 585_000] and entry.failures == 3
            assert controller.candles["dmr"][-1] == [newest, None]  # 接上的那一根没有 DMR，其余原样
        else:  # 账本没动：下一根收盘 90 秒后（+490 秒）要一次，没补上；60 秒后重试
            assert [at - START_MS for at in model.more()] == [0, 490_000, 550_000] and entry.failures == 2
            assert controller.candles["dmr"][-1][1] is not None
            assert K.behind(K.last_open(controller.candles), controller.candles_tf, clock.now_ms())  # 页面据此提示陈旧
        assert opens(entry.data)[-1] == NEWEST and len(opens(entry.data)) == 200  # 手上那一段没被洞后面的几根换掉
        # 交易所恢复：下一次到期的重试补上，DMR 齐了
        model.exchange, model.monitored = True, True
        await poll(clock, 240 if landed else 70, controller, check=check)
        assert model.more()[-1] - START_MS == (825_000 if landed else 670_000) and entry.failures == 0
        assert set(seen) == {200} and opens(controller.candles)[-1] == NEWEST + STEP
        assert all(value is not None for _, value in controller.candles["dmr"]) and controller.candles_gap is None


async def test_the_first_view_during_an_exchange_outage_shows_the_bars_behind_the_hole_and_retries_within_a_minute():
    """手上还没有补到的一段时内核没补上：只能画洞后面的那几根，但要说「没补到、稍后再试」并在 60 秒后重试，
    而不是当成补到了、等到下一根 K 线收盘。"""
    clock = ManualClock()
    model = KernelModel(clock, ledger=holed_ledger(10), monitored=True, exchange=False)
    book = K.SupplementBook()
    controller, _ = make(model, clock=clock, book=book)
    await controller.refresh_candles()
    assert opens(controller.candles) == span(NEWEST - 9 * STEP, 10) and controller.candles_gap == K.GAP_RETRY
    assert [value for _, value in controller.candles["dmr"]] == [None] * 10
    assert book.entry("BTCUSDT", "15m", clock.now_ms()).failures == 1 and not controller.link.status.lost
    await poll(clock, 55, controller)
    assert model.more() == [START_MS] and controller.candles_gap == K.GAP_RETRY
    await poll(clock, 5, controller)
    assert [at - START_MS for at in model.more()] == [0, 60_000] and len(opens(controller.candles)) == 10
    model.exchange = True
    await poll(clock, 120, controller)  # 第三次在 +180 秒：补上了
    assert [at - START_MS for at in model.more()] == [0, 60_000, 180_000]
    assert len(opens(controller.candles)) == 200 and controller.candles_gap is None


async def test_failed_larger_requests_are_logged_on_the_first_failure_and_then_about_once_an_hour(caplog):
    caplog.set_level(logging.WARNING, logger="dmr_console.live")
    for kind in ("error", "unsupplemented", "stale"):
        clock = ManualClock()
        if kind == "unsupplemented":  # 内核回答了，只有洞后面的几根
            model = KernelModel(clock, ledger=holed_ledger(10), monitored=True, exchange=False)
        else:
            model = KernelModel(clock, ledger=stale_ledger(), exchange=kind != "stale")  # stale：内核回答了，还是旧的
            model.fail_more = lost("timeout") if kind == "error" else None
        controller, _ = make(model, clock=clock)
        caplog.clear()
        await controller.refresh_candles()
        await poll(clock, 7200, controller)  # 两小时一直没补到：第 1、12、24 次各记一条
        lines = [record.getMessage() for record in caplog.records if record.name == "dmr_console.live"]
        assert len(model.more()) == 26 and len(lines) == 3, (kind, len(model.more()), lines)
        assert all(record.levelno == logging.WARNING for record in caplog.records)
        reason = "KernelUnreachable: 请求内核超时" if kind == "error" else "内核回答了，但没有补上最新的 K 线"
        assert lines == [f"K 线加大请求失败（BTCUSDT 15m），{wait} 秒后才会再试：{reason}" for wait in (60, 300, 300)], kind
        assert GOOD_TOKEN not in caplog.text
        # 补到之后再失败：又是「第一次」，再记一条
        model.fail_more, model.exchange = None, True
        await poll(clock, 300, controller)
        assert len(model.more()) == 27 and len(caplog.records) == 3
        model.fail_more, model.exchange = (lost("timeout") if kind == "error" else None), kind == "error"
        await poll(clock, 1200, controller)
        lines = [record.getMessage() for record in caplog.records]
        assert len(lines) == 4 and lines[3] == lines[0], (kind, lines)


# ------------------------------------------------------------------ 控制器：台账的界限

async def test_coming_back_to_each_of_more_pairs_than_the_book_holds_every_few_minutes_costs_one_larger_request_per_bar():
    """一个会话在 5 个陈旧合约之间轮着看，每个停 20 秒：回到同一个合约时它的等待（60 秒）早已到期。台账的容量只有 3，
    但手上还是最新的条目不丢，所以仍是每个合约每收盘一根一次，与装得下全部合约的台账一样。"""
    symbols = [f"S{i}USDT" for i in range(5)]
    counts = {}
    for capacity in (3, 100):
        clock = ManualClock()
        book = K.SupplementBook(capacity=capacity)
        models = {symbol: KernelModel(clock, ledger=stale_ledger()) for symbol in symbols}
        controller, _ = make(lambda token, **query: models[query["symbol"]](token, **query), clock=clock, book=book)
        sizes = set()
        for index in range(2 * 3600 // 20):  # 两小时，收盘 8 根
            await controller.refresh_candles({**QUERY, "symbol": symbols[index % 5]})
            assert opens(controller.candles)[-1] >= newest_closed(clock.now_ms()) - STEP and len(opens(controller.candles)) == 98
            sizes.add(len(book))
            clock.advance(20)
        counts[capacity] = [len(models[symbol].more()) for symbol in symbols]
        gaps = [b - a for symbol in symbols for a, b in zip(models[symbol].more(), models[symbol].more()[1:])]
        # 每个合约：第一次看之后 500 秒（下一根收盘 90 秒后回到它的那一次），此后每 900 秒
        assert set(gaps) == {500_000, 900_000} and max(sizes) == 5, (capacity, sorted(set(gaps)), sizes)
    assert counts[3] == counts[100] == [9] * 5, counts


async def test_the_controller_gives_the_book_the_real_time_so_pairs_nobody_looks_at_any_more_are_forgotten():
    clock = ManualClock()
    book = K.SupplementBook(capacity=2)
    symbols = [f"S{i}USDT" for i in range(5)]
    models = {symbol: KernelModel(clock, ledger=stale_ledger()) for symbol in symbols}
    controller, _ = make(lambda token, **query: models[query["symbol"]](token, **query), clock=clock, book=book)
    sizes = []
    for symbol in symbols:  # 每个合约看一眼就走，隔 1000 秒（一根多）换下一个：前面那些的等待到期了、手上的也该补了
        await controller.refresh_candles({**QUERY, "symbol": symbol})
        sizes.append(len(book))
        clock.advance(1000)
    assert sizes == [1, 2, 2, 2, 2] and [len(models[symbol].more()) for symbol in symbols] == [1] * 5


# ------------------------------------------------------------------ 控制器：健康的序列不看台账、标签跟着这一次拉取

async def test_a_healthy_answer_is_stored_as_it_is_even_when_the_ledger_holds_a_newer_run():
    """内核把新的一根写进账本要晚几十秒（kline_delay_s 最大 60 秒）；台账里那一段（加大请求时内核现向交易所取的）可以比
    基础请求新一根。基础请求健康时控制器根本不看台账：入库的就是内核回答的那个对象。"""
    clock = ManualClock()
    clock.advance((STEP - clock.now_ms() % STEP) / 1000 + 10)  # 一根 K 线刚收盘 10 秒
    latest = newest_closed(clock.now_ms())
    model = KernelModel(clock, ledger=span(latest - 300 * STEP, 300), monitored=True, delay_ms=80_000)  # 账本里还没有最新一根
    book = K.SupplementBook()
    held = book.entry("BTCUSDT", "15m", clock.now_ms())
    held.took(response(span(latest - 199 * STEP, 200)), clock.now_ms() - K.RETRY_MS)  # 台账里那一段已经有它了
    assert held.last_ms == latest and held.should_ask(None, clock.now_ms()) is False
    controller, api = make(model, clock=clock, book=book)
    answers = []
    real = api.candles

    async def spy(token, **query):
        answers.append(await real(token, **query))
        return answers[-1]

    api.candles = spy
    await controller.refresh_candles()
    assert len(answers) == 1 and controller.candles is answers[0] and model.more() == []
    assert opens(controller.candles) == span(latest - 200 * STEP, 200) and controller.candles_gap is None
    assert opens(K.compose(answers[0], held.data, "15m", 200))[-1] == latest  # 对照：看了台账的话画出来的会是另一份


async def test_the_labels_of_the_stored_candles_come_from_the_fetch_that_brought_them_not_from_a_newer_query():
    """15 分钟的拉取还在途中，操作员换了合约与周期：迟到的 15 分钟结果入库时，合约与周期的标签是它自己的。"""
    clock = ManualClock()
    hour_newest = newest_closed(START_MS, HOUR)
    models = {"15m": KernelModel(clock, ledger=span(NEWEST - 299 * STEP, 300), monitored=True),
              "1h": KernelModel(clock, tf="1h", ledger=span(hour_newest - 299 * HOUR, 300, HOUR), monitored=True)}
    gates = {"15m": asyncio.Event(), "1h": asyncio.Event()}

    async def gated(token, **query):
        await gates[query["tf"]].wait()
        return models[query["tf"]](token, **query)

    controller, api = make(gated, clock=clock)
    first = asyncio.ensure_future(controller.refresh_candles())
    await until(lambda: len(api.calls_of("candles")) == 1)
    changed = {"symbol": "ETHUSDT", "tf": "1h", "limit": 200}
    second = asyncio.ensure_future(controller.refresh_candles(changed))
    await until(lambda: controller.candles_query == changed)
    gates["15m"].set()
    await first
    assert is_contiguous(opens(controller.candles)) and len(opens(controller.candles)) == 200 and controller.candles_query == changed
    assert (controller.candles_symbol, controller.candles_tf) == ("BTCUSDT", "15m")
    gates["1h"].set()
    await second
    assert is_contiguous(opens(controller.candles), HOUR) and (controller.candles_symbol, controller.candles_tf) == ("ETHUSDT", "1h")


# ------------------------------------------------------------------ 控制器：会话结束、令牌失效

async def test_a_controller_closed_during_the_larger_request_leaves_the_labels_of_the_stored_candles_alone():
    clock = ManualClock()
    hour_newest = newest_closed(START_MS, HOUR)
    models = {"ETHUSDT": KernelModel(clock, tf="1h", ledger=span(hour_newest - 299 * HOUR, 300, HOUR), monitored=True),
              "BTCUSDT": KernelModel(clock, ledger=stale_ledger())}
    holder: list[LiveController] = []

    def answer(token, **query):
        if query.get("limit") == MORE:
            holder[0].close_nowait()  # 加大请求在途时会话结束（退出登录、过期）
        return models[query["symbol"]](token, **query)

    controller, _ = make(answer, clock=clock)
    holder.append(controller)
    await controller.refresh_candles({"symbol": "ETHUSDT", "tf": "1h", "limit": 200})
    stored = controller.candles
    assert (controller.candles_symbol, controller.candles_tf, controller.candles_gap) == ("ETHUSDT", "1h", None)
    await controller.refresh_candles(QUERY)  # 陈旧的 BTCUSDT 15m：会发加大请求
    assert controller.closed and len(models["BTCUSDT"].more()) == 1
    # 这一次的结果没有入库：三个标签仍是库里那份数据的
    assert controller.candles is stored
    assert (controller.candles_symbol, controller.candles_tf, controller.candles_gap) == ("ETHUSDT", "1h", None)


async def test_a_session_that_ended_while_waiting_for_another_sessions_larger_request_sends_none_of_its_own():
    """两个会话看同一个陈旧合约：A 的加大请求在途（拿着这个合约的锁），B 在等。等的时候 B 结束了（退出登录），或者 B 的令牌
    失效了（它的一次操作得到 401）。A 的请求挂了一分多钟后被取消、锁放开：B 不能再用自己的（死）令牌去发。"""
    for ending in ("closed", "invalid"):
        clock = ManualClock()
        model = KernelModel(clock, ledger=stale_ledger())
        started = asyncio.Event()

        async def answer(token, **query):
            if query.get("limit") == MORE and not started.is_set():
                model.requests.append((clock.now_ms(), dict(query)))
                started.set()
                await asyncio.Event().wait()  # 一直不回来，直到被取消
            return model(token, **query)

        book = K.SupplementBook()
        a, _ = make(answer, clock=clock, book=book, browser="a")
        b, _ = make(answer, clock=clock, book=book, browser="b")
        first = asyncio.ensure_future(a.refresh_candles())
        await started.wait()
        second = asyncio.ensure_future(b.refresh_candles())
        await until(lambda: len(model.plain()) == 2)  # B 的基础请求回来了
        for _ in range(5):
            await asyncio.sleep(0)  # B 停在那把锁上
        assert not second.done() and len(model.more()) == 1
        if ending == "closed":
            b.close_nowait()
        else:
            b._invalidate()  # noqa: SLF001 - 操作得到 401 时 Actions 就是这样作废会话的
        clock.advance(61)  # A 的占位到期了
        first.cancel()
        await asyncio.gather(first, second, return_exceptions=True)
        assert first.cancelled() and second.done() and not second.cancelled() and second.exception() is None
        assert len(model.more()) == 1, ending  # B 没有发
        if ending == "closed":
            assert b.candles is None and b.candles_symbol is None
        other, _ = make(answer, clock=clock, book=book, browser="c")  # 活着的会话照常补
        await other.refresh_candles()
        assert len(model.more()) == 2 and opens(other.candles)[-1] == newest_closed(clock.now_ms())


# ================================================================== 第三轮评审之后补的（review-findings.json 的 round3）

# ------------------------------------------------------------------ 纯逻辑：没补上的回答还接不接得上手上那一段

def test_a_short_answer_behind_a_hole_is_kept_out_only_while_it_still_continues_the_run_on_hand():
    """「没补上的回答不换掉手上更长的一段」只在它还接得上时成立：回答那一段的首根不晚于手上最新一根的下一根。
    再晚（中间缺了 K 线，``compose`` 没法把新的接在手上那一段后面）就照第二轮之前那样换上，仍算没补到。"""
    for tf, step in (("15m", STEP), ("1h", HOUR)):
        now = START_MS
        newest = newest_closed(now, step)
        old = span(newest - 2299 * step, 300, step)  # 账本里的旧 K 线
        entry = K.Supplement(tf)
        entry.took(response(old + span(newest - 97 * step, 98, step), tf=tf), now)  # 手上：补到的 98 根，最新一根是 newest
        held = entry.data
        assert len(opens(held)) == 98 and entry.last_ms == newest and entry.failures == 0, tf
        # 首根正好是手上最新一根的下一根：接得上 → 手上的不动，算没补到
        entry.took(response(old + span(newest + step, 3, step), tf=tf), now + 1)
        assert entry.data is held and entry.last_ms == newest and entry.failures == 1, tf
        # 首根更早（与手上那一段重叠）：一样不动
        entry.took(response(old + span(newest - 5 * step, 9, step), tf=tf), now + 2)
        assert entry.data is held and entry.last_ms == newest and entry.failures == 2, tf
        # 首根再晚一个周期（中间缺了 newest + step 这一根）：接不上 → 换上，仍算没补到（照常退避）
        entry.took(response(old + span(newest + 2 * step, 3, step), tf=tf), now + 3)
        assert opens(entry.data) == span(newest + 2 * step, 3, step) and entry.last_ms == newest + 4 * step, tf
        assert [value for _, value in entry.data["dmr"]] == [None] * 3  # 接在洞后面：DMR 置空
        assert entry.failures == 3 and entry.not_before_ms == now + 3 + 4 * K.RETRY_MS, tf
        assert entry.should_ask(newest + 4 * step, entry.not_before_ms)  # 最近一次没补到：到时候照常重试
        # 之后这一段逐根变长，照旧换上（不比手上的短）；满 98 根就是完整的回答
        entry.took(response(old + span(newest + 2 * step, 4, step), tf=tf), now + 4)
        assert len(opens(entry.data)) == 4 and entry.last_ms == newest + 5 * step and entry.failures == 4, tf
        entry.took(response(old + span(newest + 2 * step, 98, step), tf=tf), now + 5)
        assert len(opens(entry.data)) == 98 and entry.last_ms == newest + 99 * step and entry.failures == 0, tf


def test_an_answer_lacking_one_bar_of_the_exchange_is_taken_once_its_run_starts_after_the_missing_bar():
    """评审的情形（纯逻辑）：不监控的合约，手上是补到的 98 根；交易所自己缺了手上最新一根的下一根 G。"""
    now = START_MS
    old = span(NEWEST - 2299 * STEP, 300)
    missing = NEWEST + STEP
    entry = K.Supplement("15m")
    entry.took(response(old + span(NEWEST - 97 * STEP, 98)), now)
    held = entry.data
    # G 该到了而交易所没有：回答里最新的一段还是到 G 的前一根，只有 97 根（内核要的 98 根里少了 G）→ 手上的 98 根留着，算没补到
    entry.took(response(old + span(NEWEST - 96 * STEP, 97)), now + 1)
    assert entry.data is held and entry.last_ms == NEWEST and entry.failures == 1
    # G 的下一根收盘了：回答里最新的一段从 G 之后开始，接不上手上那一段 → 换上（否则图表一直停在 G 的前一根）
    entry.took(response(old + span(NEWEST - 95 * STEP, 96) + [missing + STEP]), now + 2)
    assert opens(entry.data) == [missing + STEP] and entry.last_ms == missing + STEP and entry.failures == 2
    # 画出来的是这一根：基础请求给的是账本里的旧 K 线，没有可以接的
    view = K.compose(response(old[-200:]), entry.data, "15m", 200)
    assert opens(view) == [missing + STEP] and view["dmr"] == [[missing + STEP, None]]
    assert K.gap_note(response(old[-200:]), view, 200, failed=entry.failures > 0) == K.GAP_RETRY


# ------------------------------------------------------------------ 控制器：交易所自己的数据里缺了一根

async def exchange_lacking_a_bar(tf: str, step: int) -> None:
    """不监控的合约、账本里是旧的（热修的主要情形），手上已有补到的 98 根。交易所自己的数据里缺了一根 G（在它最新的 98 根
    以内）：内核取数成功，回答里最新的连续一段是 G 之后的那几根——接在洞后面、不到 98 根。图表要跟着最新的走（G 之后的
    那一段，从 1 根长起，页面是「没补到、稍后再试」的说明），不能一直停在 G 的前一根。"""
    clock = ManualClock()
    newest = newest_closed(clock.now_ms(), step)
    model = KernelModel(clock, tf=tf, ledger=span(newest - 2299 * step, 300, step))  # 不监控：账本里只有 300 根旧的
    book = K.SupplementBook()
    controller, _ = make(model, clock=clock, book=book)
    await controller.refresh_candles({"symbol": "BTCUSDT", "tf": tf, "limit": 200})
    entry = book.entry("BTCUSDT", tf, clock.now_ms())
    assert opens(controller.candles) == span(newest - 97 * step, 98, step) and entry.failures == 0, tf  # 手上有补到的一段
    missing = newest + 2 * step  # 交易所将缺这一根（现在还没开盘；它的前一根正常收盘、正常补到）
    model.exchange_lacks.add(missing)
    seen: list[int] = []

    def check(c: LiveController) -> None:
        times, now = opens(c.candles), clock.now_ms()
        where = (tf, (now - START_MS) // 1000)
        assert is_contiguous(times, step) and missing not in times, where
        assert (newest_closed(now, step) - times[-1]) // step <= 2, where  # 最多落后两根（缺的那一根与它的下一根）
        assert [stamp for stamp, _ in c.candles["dmr"]] == times, where
        # 所示这一段接在洞后面：前 n 根的 DMR 为空，其余是内核给的值
        assert [value is None for _, value in c.candles["dmr"]] == [i < K.DMR_WINDOW[tf] for i in range(len(times))], where
        assert c.candles_gap == (K.GAP_RETRY if len(times) < FETCHED else K.GAP), where  # 短的时候说「没补到、稍后再试」
        if not seen or seen[-1] != len(times):
            seen.append(len(times))

    await poll(clock, 6 * step // 1000, controller, check=check)  # 收盘 6 根：G 的前一根、G（没有）、G 之后的 4 根
    # 手上的 98 根留到 G 的下一根取到为止，然后是 G 之后的那一段，逐根变长
    assert seen[0] == 98 and len(seen) >= 4 and seen[1:] == list(range(1, len(seen))), (tf, seen)
    assert opens(controller.candles)[0] == missing + step and opens(entry.data) == opens(controller.candles), tf
    assert entry.failures > 0 and not controller.link.status.lost and "candles" not in controller.errors, tf
    gaps = [b - a for a, b in zip(model.more(), model.more()[1:])]
    assert min(gaps) >= K.RETRY_MS and max(gaps) <= step + K.DUE_GRACE_MS, (tf, gaps)  # 预算照旧：至少隔 60 秒
    # 交易所补上了这一根：下一次到期的重试拿到完整的 98 根
    model.exchange_lacks.clear()
    await poll(clock, 300, controller)
    assert opens(controller.candles) == span(newest_closed(clock.now_ms(), step) - 97 * step, 98, step), tf
    assert controller.candles_gap == K.GAP and entry.failures == 0, tf
    assert not K.behind(K.last_open(controller.candles), controller.candles_tf, clock.now_ms()), tf


async def test_a_bar_missing_from_the_exchange_does_not_freeze_an_unmonitored_15m_chart_at_the_bar_before_it():
    await exchange_lacking_a_bar("15m", STEP)


async def test_a_bar_missing_from_the_exchange_does_not_freeze_an_unmonitored_1h_chart_at_the_bar_before_it():
    await exchange_lacking_a_bar("1h", HOUR)

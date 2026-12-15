"""引擎模式的数据通路（P4 接口约定 §6.5、§6.6 前三条、§6.3、§6.4 /kline，§9.1 C1）：客户端三个新方法、``timeout_s`` 传与不传、
操作请求在引擎模式下的时限、控制器选状态条生成函数、任务与订单两部分的拉取、K 线的缺省周期与周期表。假传输、假内核，不联网。"""
from __future__ import annotations

import asyncio
import json

import pytest

from console_kit import (GOOD_TOKEN, START_MS, EngineFakeKernelClient, FakeKernel, FakeKernelClient, ManualClock, lost,
                         make_engine_state, make_state)
from dmr_console import candlerun as K
from dmr_console import client as client_module
from dmr_console import engineviews as EV
from dmr_console import operations as O
from dmr_console.client import DEFAULT_TIMEOUT_S, KernelClient, KernelError, KernelUnreachable
from dmr_console.live import LiveController
from dmr_console.session import ConsoleSession

BASE = "http://127.0.0.1:18200/api/v1"


def make_client(kernel: FakeKernel, **kw) -> KernelClient:
    return KernelClient(BASE, transport=kernel.transport(), **kw)


def make_controller(api=None, *, env_hint=None):
    api = api or EngineFakeKernelClient()
    clock = ManualClock()
    session = ConsoleSession(browser_id="b1", token=GOOD_TOKEN, operator="dev1", session_id="s1", idle_timeout_min=30.0,
                             opened_ms=clock.now_ms(), last_seen_ms=clock.now_ms())
    return LiveController(api, session, clock, operations_enabled=True, env_hint=env_hint), api


# ------------------------------------------------------------------ 客户端：三个新方法

async def test_engine_symbols_returns_the_whole_object():
    kernel = FakeKernel()
    body = {"items": [{"symbol": "BTCUSDT"}], "cycle": {"cycle_id": 41}, "engine": {"link": "ok"}}
    kernel.reply("GET", "/engine/symbols", body)
    assert await make_client(kernel).engine_symbols(GOOD_TOKEN) == body
    sent = kernel.requests[0]
    assert sent.url.path == "/api/v1/engine/symbols" and sent.headers["authorization"] == f"Bearer {GOOD_TOKEN}"


async def test_engine_symbol_quotes_the_symbol_and_sends_cycles():
    kernel = FakeKernel()
    body = {"symbol": "1000PEPEUSDT", "cycles": [], "orders": [], "gate_events": [], "engine": {"link": "ok"}}
    kernel.reply("GET", "/engine/symbols/1000PEPEUSDT", body)
    client = make_client(kernel)
    assert await client.engine_symbol(GOOD_TOKEN, "1000PEPEUSDT") == body
    assert kernel.requests[0].url.params["cycles"] == "20"
    await client.engine_symbol(GOOD_TOKEN, "1000PEPEUSDT", cycles=5)
    assert kernel.requests[1].url.params["cycles"] == "5"
    kernel.reply("GET", "/engine/symbols/A/B", body)
    await client.engine_symbol(GOOD_TOKEN, "A/B")
    assert kernel.requests[2].url.raw_path.startswith(b"/api/v1/engine/symbols/A%2FB")  # 斜杠被转义，路径不会被拆开


async def test_engine_fills_sends_only_set_parameters():
    kernel = FakeKernel()
    kernel.reply("GET", "/engine/fills", {"items": [], "engine": {"link": "ok"}})
    client = make_client(kernel)
    assert await client.engine_fills(GOOD_TOKEN, limit=200, symbol=None) == {"items": [], "engine": {"link": "ok"}}
    assert dict(kernel.requests[0].url.params) == {"limit": "200"}


async def test_engine_methods_follow_the_existing_error_rules():
    kernel = FakeKernel()
    kernel.reply("GET", "/engine/symbols", [1, 2])  # 不是对象：按协议错误（失联）
    with pytest.raises(KernelUnreachable) as caught:
        await make_client(kernel).engine_symbols(GOOD_TOKEN)
    assert caught.value.kind == "protocol"
    with pytest.raises(KernelError) as refused:  # 缺省模式的内核：404 信封，内核活着
        await make_client(kernel).engine_fills(GOOD_TOKEN)
    assert (refused.value.status, refused.value.code) == (404, "not_found")


# ------------------------------------------------------------------ 客户端：timeout_s 传与不传

class _WaitSpy:
    def __init__(self) -> None:
        self.timeouts: list[float] = []
        self._real = asyncio.wait_for

    async def __call__(self, awaitable, timeout):
        self.timeouts.append(timeout)
        return await self._real(awaitable, timeout)


async def test_post_without_timeout_uses_the_default_three_seconds_and_no_request_timeout(monkeypatch):
    spy = _WaitSpy()
    monkeypatch.setattr(client_module.asyncio, "wait_for", spy)
    kernel = FakeKernel()
    kernel.reply("POST", "/ops/start", {"op_id": "a", "status": "succeeded", "result": {}})
    await make_client(kernel).post(GOOD_TOKEN, "/ops/start", {"op_id": "a"})
    assert DEFAULT_TIMEOUT_S == 3.0 and spy.timeouts == [3.0]
    assert kernel.requests[0].extensions["timeout"] == {"connect": 1.0, "read": 3.0, "write": 3.0, "pool": 3.0}


async def test_post_with_timeout_uses_it_for_both_limits(monkeypatch):
    spy = _WaitSpy()
    monkeypatch.setattr(client_module.asyncio, "wait_for", spy)
    kernel = FakeKernel()
    kernel.reply("POST", "/ops/close_one", {"op_id": "a", "status": "running", "result": {"status": "running"}})
    answer = await make_client(kernel).post(GOOD_TOKEN, "/ops/close_one", {"op_id": "a"}, timeout_s=8.0)
    assert answer["status"] == "running"
    assert spy.timeouts == [8.0]
    assert kernel.requests[0].extensions["timeout"] == {"connect": 1.0, "read": 8.0, "write": 8.0, "pool": 8.0}
    assert json.loads(kernel.requests[0].content) == {"op_id": "a"}


async def test_a_short_explicit_timeout_still_means_lost_with_kind_timeout():
    kernel = FakeKernel()
    kernel.hang("POST", "/ops/stop")
    with pytest.raises(KernelUnreachable) as caught:
        await make_client(kernel).post(GOOD_TOKEN, "/ops/stop", {}, timeout_s=0.05)
    assert caught.value.kind == "timeout"


# ------------------------------------------------------------------ 操作：引擎模式下 /ops/ 传 8 秒，缺省模式那一句调用原样

async def test_engine_mode_ops_posts_carry_the_engine_timeout():
    controller, api = make_controller()
    await controller.refresh(["state"])
    assert controller.is_engine() is True
    api.set("POST /ops/close_one", {"op_id": "x", "status": "running", "result": {"status": "running"}})
    outcome = await controller.actions.call("close_one", "/ops/close_one", lambda op: O.close_one_payload(op, 1, 3))
    assert outcome.ok and outcome.status == "running"
    assert api.post_timeouts == [("/ops/close_one", EV.ENGINE_OPS_TIMEOUT_S)] and EV.ENGINE_OPS_TIMEOUT_S == 8.0


async def test_engine_mode_seat_posts_do_not_carry_a_timeout():
    controller, api = make_controller()
    await controller.refresh(["state"])
    await controller.actions.seat("acquire")
    assert api.post_timeouts == [("/seat/acquire", None)]


async def test_engine_hint_without_state_is_enough_for_the_timeout():
    controller, api = make_controller(env_hint="engine")
    await controller.actions.call("stop", "/ops/stop", lambda op: O.stop_payload(op, 1))
    assert api.post_timeouts[0] == ("/ops/stop", 8.0)


async def test_default_mode_posts_call_the_old_three_argument_form():
    controller, api = make_controller(FakeKernelClient())  # 现有假内核：post(token, path, body) 不认识 timeout_s
    await controller.refresh(["state"])
    assert controller.is_engine() is False
    outcome = await controller.actions.call("start", "/ops/start", lambda op: O.start_payload(op, 12))
    assert outcome.ok and api.posts_to("/ops/start")[0]["model_version"] == 12


async def test_engine_timeout_is_still_lost_and_keeps_the_op_id_for_the_retry():
    controller, api = make_controller()
    await controller.refresh(["state"])
    api.set("POST /ops/partial_close/confirm", lost("timeout"))
    first = await controller.actions.call("partial", "/ops/partial_close/confirm", lambda op: {"op_id": op})
    assert first.unreachable and not first.ok
    api.set("POST /ops/partial_close/confirm", {"op_id": "y", "status": "succeeded", "result": {}})
    await controller.actions.call("partial", "/ops/partial_close/confirm", lambda op: {"op_id": op})
    ids = [b["op_id"] for b in api.posts_to("/ops/partial_close/confirm")]
    assert ids[0] == ids[1]  # 结果未知：重试用同一个号，内核按第一次的记录作答


# ------------------------------------------------------------------ 控制器：状态条、任务与订单、K 线

async def test_status_bar_switches_to_the_engine_fields_by_state_env():
    controller, _ = make_controller()
    assert [c.key for c in controller.status_bar().chips][:3] == ["model", "gate", "suppressions"]  # 还没有状态、没有提示：缺省
    await controller.refresh(["state"])
    assert controller.env_hint == "engine"
    assert [c.key for c in controller.status_bar().chips] == list(EV.ENGINE_STATUS_BAR_FIELDS)
    hinted, _ = make_controller(env_hint="engine")
    assert len(hinted.status_bar().chips) == 16 and hinted.status_bar().has_data is False


async def test_default_state_keeps_the_22_field_status_bar():
    controller, _ = make_controller(FakeKernelClient())
    await controller.refresh(["state"])
    assert len(controller.status_bar().chips) == 22 and controller.is_engine() is False


async def test_engine_parts_are_fetched_only_when_asked_and_stored_with_versions():
    api = EngineFakeKernelClient()
    api.set("engine_symbols", {"items": [{"symbol": "BTCUSDT"}], "cycle": None, "engine": {"link": "ok"}})
    api.set("orders", {"system": [{"kind": "open"}], "exchange_open": [], "exchange_algo": [], "snapshot_ms": START_MS})
    controller, _ = make_controller(api)
    await controller.refresh()
    assert not api.calls_of("engine_symbols") and not api.calls_of("orders") and not api.calls_of("engine_fills")
    await controller.refresh_engine_symbols()
    await controller.refresh_orders()
    await controller.refresh_engine_fills()
    await controller.refresh_engine_symbol("ETHUSDT", cycles=7)
    assert controller.engine_symbols["items"] == [{"symbol": "BTCUSDT"}]
    assert controller.orders["system"] == [{"kind": "open"}]
    assert controller.engine_fills == {"items": [], "engine": {"link": "ok"}}
    assert controller.engine_symbol["symbol"] == "ETHUSDT" and controller.engine_symbol_query == "ETHUSDT"
    assert [controller.versions[p] for p in ("engine_symbols", "orders", "engine_fills", "engine_symbol")] == [1, 1, 1, 1]
    assert api.calls[-1][2] == {"cycles": 7}
    fills_calls = [kw for (name, _, kw) in api.calls if name == "engine_fills"]
    assert fills_calls == [{"limit": 200}]


async def test_engine_parts_refresh_if_due_and_transport_failure_means_lost():
    controller, api = make_controller()
    assert await controller.refresh_engine_symbols_if_due(max_age_s=5) is True
    assert await controller.refresh_engine_symbols_if_due(max_age_s=5) is False
    api.set("orders", lost())
    await controller.refresh_orders()
    assert controller.link.status.lost is True and controller.orders is None
    api.heal()
    api.set("engine_fills", KernelError(404, "not_found", "没有这个接口"))
    await controller.refresh_engine_fills()
    assert controller.link.status.lost is False and controller.errors["engine_fills"] == "没有这个接口"


async def test_engine_symbol_without_a_symbol_does_nothing():
    controller, api = make_controller()
    await controller.refresh_engine_symbol()
    assert not api.calls_of("engine_symbol") and controller.engine_symbol is None


async def test_kline_query_uses_the_short_timeframe_in_engine_mode():
    controller, _ = make_controller()
    assert controller.kline_query() == {"symbol": "BTCUSDT", "tf": "15m", "limit": 200}  # 没有状态：原样
    await controller.refresh(["state"])
    assert controller.kline_query() == {"symbol": "BTCUSDT", "tf": "30m", "limit": 200}
    assert controller.candles_query == {"symbol": "BTCUSDT", "tf": "15m", "limit": 200}  # 记住的查询本身不动
    controller.candles_query = {"symbol": "ETHUSDT", "tf": "2h", "limit": 200}
    assert controller.kline_query()["tf"] == "2h"  # 已是两个周期之一：不换


async def test_kline_query_is_unchanged_in_default_mode():
    controller, _ = make_controller(FakeKernelClient())
    await controller.refresh(["state"])
    assert controller.kline_query() == {"symbol": "BTCUSDT", "tf": "15m", "limit": 200}


def engine_candles(times, dmr_values):
    return {"candles": [[t, "1", "2", "0.5", "1.5", "10"] for t in times], "dmr": [[t, v] for t, v in zip(times, dmr_values)],
            "dmr_source": "engine_ledger", "trades": [], "stops": []}


async def test_engine_candles_use_engine_periods_keep_raw_dmr_and_never_ask_for_more():
    step = EV.period_ms("30m")
    first = START_MS - START_MS % step - 10 * step
    times = [first + i * step for i in range(3)] + [first + i * step for i in range(5, 9)]  # 中间缺两根
    data = engine_candles(times, [0.1, 0.2, 0.3, 0.4, 0.5, None, 0.7])
    api = EngineFakeKernelClient()
    api.set("candles", data)
    controller, _ = make_controller(api)
    await controller.refresh(["state"])
    await controller.refresh_candles({"symbol": "BTCUSDT", "tf": "30m", "limit": 7})
    assert len(api.calls_of("candles")) == 1  # 不发加大请求
    view = controller.candles
    assert [c[0] for c in view["candles"]] == times[3:]  # 最新的连续一段
    assert view["dmr"] == [[t, v] for t, v in zip(times[3:], [0.4, 0.5, None, 0.7])]  # 原值，不把洞后面的前 n 根置空
    assert (controller.candles_symbol, controller.candles_tf, controller.candles_gap) == ("BTCUSDT", "30m", K.GAP)


# ------------------------------------------------------------------ candlerun 的可选参数

def test_candlerun_defaults_are_unchanged_and_engine_periods_are_opt_in():
    assert K.PERIOD_MS == {"15m": 900_000, "1h": 3_600_000} and K.DMR_WINDOW == {"15m": 12, "1h": 6}
    step = EV.period_ms("2h")
    times = [i * step for i in range(3)] + [i * step for i in range(4, 6)]
    data = engine_candles(times, [1, 2, 3, 4, 5])
    assert K.contiguous(data, "2h") is data  # 缺省周期表不认 2h：原样
    trimmed = K.contiguous(data, "2h", periods=EV.ENGINE_PERIOD_MS, dmr_window=None)
    assert [c[0] for c in trimmed["candles"]] == times[3:] and trimmed["dmr"] == [[times[3], 4], [times[4], 5]]
    assert K.newer_due(times[-1], "2h", times[-1] + 3 * step) is False
    assert K.newer_due(times[-1], "2h", times[-1] + 3 * step, periods=EV.ENGINE_PERIOD_MS) is True
    assert K.behind(times[-1], "2h", times[-1] + 2 * step + K.BEHIND_GRACE_MS, periods=EV.ENGINE_PERIOD_MS) is True
    assert K.wants_more(data, "2h", 5, times[-1] + 3 * step) is False
    assert K.wants_more(data, "2h", 5, times[-1] + 3 * step, periods=EV.ENGINE_PERIOD_MS) is True
    composed = K.compose(data, None, "2h", 5, periods=EV.ENGINE_PERIOD_MS, dmr_window=None)
    assert composed["dmr"] == [[times[3], 4], [times[4], 5]]


def test_candlerun_default_dmr_window_still_blanks_after_a_gap():
    step = K.PERIOD_MS["1h"]
    times = [i * step for i in range(2)] + [i * step for i in range(3, 12)]
    data = engine_candles(times, list(range(len(times))))
    trimmed = K.contiguous(data, "1h")
    assert [v for _, v in trimmed["dmr"]][:7] == [None] * 6 + [8]  # 1h 的 n 是 6：洞后面的前 6 根置空（原规则）

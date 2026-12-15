"""门面 ``EngineBridge`` 读引擎账本的两类读（P4 §4.3）。

- 轮询类的读（``max_age_ms > 0``）：缓存不够新时合并成一次「共享的读」，同一时刻最多一个线程在替轮询读快照；
- 现读（``max_age_ms = 0``）：自己读一次，不等任何人、也不被任何人等；
- ``read()``（各列表接口）同时最多 4 个线程在读；
- 读取器卡住时，写入器照常把设置文件写出去。

读取器换成可以挡住的替身（``threading.Event``）。所有挡住的线程在用例结束前都放开；等待都带上限，等不到由上限兜底。
"""
from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import pytest

from dmr_kernel import bridge as bridge_module
from dmr_kernel.bridge import EngineBridge, bridge_layout
from dmr_kernel.core.clock import ManualClock
from dmr_kernel.ledger.engine_reader import EngineSnapshot
from tests.unit.ops_engine.engine_ops_kit import engine_world
from tests.unit.bridge.bridge_kit import T0

NOW = T0 + 5000
LIMIT_S = 50          # 等待的上限（只防挂死，不是性能要求）


class GateReader:
    """读取器替身：每次 ``snapshot()`` / ``rows()`` 记一笔，然后挡在 ``release`` 上（``block`` 为假时不挡）。"""

    def __init__(self, clock: ManualClock) -> None:
        self.clock = clock
        self.release = threading.Event()
        self.block = True
        self.block_only_first = False
        self._lock = threading.Lock()
        self.snapshots = 0
        self.rows_in = 0
        self.rows_max = 0

    def snapshot(self) -> EngineSnapshot:
        read_ms = self.clock.now_ms()
        with self._lock:
            self.snapshots += 1
            number = self.snapshots
        if self.block and not (self.block_only_first and number > 1):
            self.release.wait(60)
        return EngineSnapshot(available=False, reason=f"read-{number}", read_ms=read_ms, pointer=None)

    def rows(self, tag: str) -> str:
        with self._lock:
            self.rows_in += 1
            self.rows_max = max(self.rows_max, self.rows_in)
        try:
            if self.block:
                self.release.wait(60)
            return tag
        finally:
            with self._lock:
                self.rows_in -= 1


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock(NOW)


@pytest.fixture
def gate(clock):
    reader = GateReader(clock)
    yield reader
    reader.release.set()                                     # 不留下挡住的线程


def facade(tmp_path: Path, clock: ManualClock, reader: GateReader) -> EngineBridge:
    return EngineBridge(layout=bridge_layout(tmp_path / "bridge"), clock=clock, reader=reader, writer=None,
                        commands=None, config_get=lambda key: None, lists=None, kernel_boot_id="k1")


async def until(condition, what: str) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + LIMIT_S
    while not condition():
        assert loop.time() < deadline, what
        await asyncio.sleep(0.005)


async def test_p4_ten_concurrent_polling_reads_trigger_one_read(tmp_path, clock, gate):
    engine = facade(tmp_path, clock, gate)
    polls = [asyncio.ensure_future(engine.snapshot()) for _ in range(10)]
    await until(lambda: gate.snapshots == 1, "第一次读没有开始")
    await asyncio.sleep(0.05)
    assert gate.snapshots == 1                               # 其余九个在等同一次读
    gate.release.set()
    results = await asyncio.wait_for(asyncio.gather(*polls), timeout=LIMIT_S)
    assert gate.snapshots == 1 and all(result is results[0] for result in results)
    assert results[0].reason == "read-1"
    assert await engine.snapshot() is results[0]             # 缓存够新：直接用
    assert gate.snapshots == 1


async def test_p4_a_fresh_read_does_not_wait_for_a_stuck_polling_read(tmp_path, clock, gate):
    gate.block_only_first = True
    engine = facade(tmp_path, clock, gate)
    poll = asyncio.ensure_future(engine.snapshot())
    await until(lambda: gate.snapshots == 1, "轮询的读没有开始")
    clock.advance(10)
    fresh = await asyncio.wait_for(engine.snapshot(max_age_ms=0), timeout=LIMIT_S)
    assert fresh.reason == "read-2" and fresh.read_ms == NOW + 10 and not poll.done()   # 自己读，没等轮询那一次
    assert engine._cached is fresh
    gate.release.set()
    stale = await asyncio.wait_for(poll, timeout=LIMIT_S)
    assert stale.reason == "read-1"
    assert engine._cached is fresh                           # 先开始的那一次后读完：不拿旧的盖掉新的


async def test_p4_two_concurrent_fresh_reads_each_read_once(tmp_path, clock, gate):
    engine = facade(tmp_path, clock, gate)
    first = asyncio.ensure_future(engine.snapshot(max_age_ms=0))
    second = asyncio.ensure_future(engine.snapshot(max_age_ms=0))
    await until(lambda: gate.snapshots == 2, "两次现读没有同时进行")   # 两个都在读：谁也没等谁
    gate.release.set()
    one, two = await asyncio.wait_for(asyncio.gather(first, second), timeout=LIMIT_S)
    assert {one.reason, two.reason} == {"read-1", "read-2"} and gate.snapshots == 2


async def test_p4_a_cancelled_poller_does_not_cancel_the_shared_read(tmp_path, clock, gate):
    engine = facade(tmp_path, clock, gate)
    leaving = asyncio.ensure_future(engine.snapshot())
    staying = asyncio.ensure_future(engine.snapshot())
    await until(lambda: gate.snapshots == 1, "共享的读没有开始")
    leaving.cancel()
    await asyncio.sleep(0)
    gate.release.set()
    result = await asyncio.wait_for(staying, timeout=LIMIT_S)
    assert leaving.cancelled() and result.reason == "read-1" and gate.snapshots == 1


async def test_p4_list_reads_run_at_most_four_at_a_time(tmp_path, clock, gate):
    assert bridge_module.ENGINE_READ_SLOTS == 4
    engine = facade(tmp_path, clock, gate)
    reads = [asyncio.ensure_future(engine.read("rows", f"r{index}")) for index in range(7)]
    await until(lambda: gate.rows_in == 4, "四个读没有开始")
    await asyncio.sleep(0.05)
    assert gate.rows_in == 4                                 # 第五个起排队
    gate.release.set()
    assert await asyncio.wait_for(asyncio.gather(*reads), timeout=LIMIT_S) == [f"r{index}" for index in range(7)]
    assert gate.rows_max == 4


async def test_p4_the_writer_still_writes_while_the_ledger_read_is_stuck(tmp_path):
    with engine_world(tmp_path) as world:
        await world.begin()
        released = threading.Event()
        real_snapshot = world.reader.snapshot
        entered: list[int] = []

        def stuck_snapshot():
            entered.append(1)
            released.wait(60)
            return real_snapshot()

        world.reader.snapshot = stuck_snapshot
        world.clock.advance(2000)                            # 缓存过期：轮询要真的去读
        try:
            polls = [asyncio.ensure_future(world.facade.snapshot()) for _ in range(5)]
            fresh = asyncio.ensure_future(world.facade.snapshot(max_age_ms=0))
            await until(lambda: len(entered) == 2, "读没有开始")
            world.clock.advance(1000)
            assert world.settings()["written_ms"] < world.clock.now_ms()
            assert await asyncio.wait_for(world.writer.write_now(), timeout=LIMIT_S) is True
            assert world.settings()["written_ms"] == world.clock.now_ms() and not released.is_set()
            assert len(entered) == 2                         # 五个轮询共用一次读，现读自己一次
        finally:
            released.set()
        await asyncio.wait_for(asyncio.gather(*polls, fresh), timeout=LIMIT_S)

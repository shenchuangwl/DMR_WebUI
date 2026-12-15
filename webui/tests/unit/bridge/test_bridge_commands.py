"""bridge：目录布局、币种和编号的换算、写入方的锁；指令文件（CommandChannel）和回执的读取。

指令文件的写法要让引擎的指令线程读得进去：文件名 ``{序号:06d}-{操作号}.json``、恰好九个键、操作号合乎引擎的规则。
假引擎（``bridge_kit.FakeEngine``）照引擎的规则读指令、写回执。
"""
from __future__ import annotations

import asyncio
import fcntl
import hashlib
import os
import re
import time
from pathlib import Path

import pytest

from bridge_kit import T0, FakeEngine, make_bridge_dirs, read_json, write_json
from dmr_kernel import bridge
from dmr_kernel.bridge import writer as writer_module
from dmr_kernel.bridge.writer import (
    ACK_POLL_S,
    ACK_WAIT_S,
    COMMAND_KINDS,
    EXPIRY_MARGIN_S,
    CommandChannel,
    SentCommand,
)
from dmr_kernel.core.clock import ManualClock

ENGINE_OP_ID_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}$")   # 抄自引擎的 control_reader.py:23
COMMAND_KEYS = ["op_id", "kind", "symbol", "side", "fraction", "model", "operator", "created_ms", "expires_ms"]
CONSOLE_OP_ID = "c-0123456789abcdef0123456789abcdef"                   # 控制台生成的操作号的样子


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock(T0)


@pytest.fixture
def layout(tmp_path) -> bridge.BridgeLayout:
    return bridge.bridge_layout(make_bridge_dirs(tmp_path / "bridge"))


@pytest.fixture
def channel(layout, clock) -> CommandChannel:
    return CommandChannel(layout=layout, clock=clock)


def command_files(layout) -> list[str]:
    return sorted(name for name in os.listdir(layout.commands) if name != "done")


def leftovers(layout) -> list[str]:
    """桥接目录里所有以 . 开头的临时文件。"""
    found = []
    for base, _dirs, names in os.walk(layout.root):
        found.extend(os.path.join(base, n) for n in names if n.startswith(".") and n.endswith(".tmp"))
    return found


# ---------------------------------------------------------------- 目录布局


def test_layout_matches_the_engine_side_paths(tmp_path):
    root = tmp_path / "bridge"
    layout = bridge.bridge_layout(root)
    assert layout.root == root and layout.control == root / "control"
    assert layout.settings == root / "control" / "settings.json"
    assert layout.watchlist == root / "control" / "watchlist.json"
    assert layout.commands == root / "control" / "commands"
    assert layout.commands_done == root / "control" / "commands" / "done"
    assert layout.acks == root / "control" / "acks"
    assert layout.pointer == root / "engine_current.json"
    assert layout.db_live == root / "engine.sqlite" and layout.db_dry == root / "engine_dry.sqlite"
    assert layout.writer_lock == root / "control" / ".kernel_writer.lock"
    assert not root.exists()                                        # 纯函数：不建目录
    assert bridge.bridge_layout(Path("relative/dir")).root.is_absolute()
    assert bridge.ENGINE_LOST_MS == 60_000


# ---------------------------------------------------------------- 币种、编号


@pytest.mark.parametrize("raw, expected", [
    ("CYSUSDT", "CYS/USDT"), ("1000PEPEUSDT", "1000PEPE/USDT"), ("EULUSDT", "EUL/USDT"),
    ("USDT", None), ("CYSUSDC", None), ("CYS/USDT", None), ("CYS-USDT", None), ("../XUSDT", None), ("", None),
    ("cysusdt", None), (None, None), (5, None),
])
def test_to_engine_symbol(raw, expected):
    assert bridge.to_engine_symbol(raw) == expected


def test_to_raw_symbol():
    assert bridge.to_raw_symbol("CYS/USDT") == "CYSUSDT"
    assert bridge.to_raw_symbol("CYS/USDT:USDT") == "CYSUSDT"
    assert bridge.to_raw_symbol("1000PEPE/USDT") == "1000PEPEUSDT"
    assert bridge.to_raw_symbol(bridge.to_engine_symbol("EULUSDT")) == "EULUSDT"


def test_position_id_is_a_48_bit_number_that_depends_on_entry_time():
    pid = bridge.position_id("short", "EUL/USDT", "long", T0)
    expected = int.from_bytes(hashlib.sha256(f"short|EUL/USDT|long|{T0}".encode("utf-8")).digest()[:6], "big")
    assert pid == expected and 0 <= pid < 2 ** 48
    assert bridge.position_id("short", "EUL/USDT", "long", T0 + 1) != pid          # 平掉再开的仓编号不同
    assert bridge.position_id("short", "EUL/USDT", "short", T0) != pid
    assert bridge.position_id("long", "EUL/USDT", "long", T0) != pid
    assert bridge.position_id("short", "EUL/USDT", "long", None) == bridge.position_id("short", "EUL/USDT", "long", 0)
    assert bridge.position_id("untracked", "TIA/USDT", "long", None) == int.from_bytes(
        hashlib.sha256(b"untracked|TIA/USDT|long|0").digest()[:6], "big")


def test_command_op_id_keeps_engine_safe_ids_and_hashes_the_rest():
    assert bridge.command_op_id(CONSOLE_OP_ID) == CONSOLE_OP_ID                      # 第一种：原样
    assert bridge.command_op_id("abc") == "abc" and bridge.command_op_id("a.b_c-9") == "a.b_c-9"
    child = f"{CONSOLE_OP_ID}:ca"                                                    # 第二种：带冒号的子操作号
    hashed = bridge.command_op_id(child)
    assert hashed == "x-" + hashlib.sha256(child.encode("utf-8")).hexdigest()[:32]
    assert ENGINE_OP_ID_RE.match(hashed) and len(hashed) == 34
    for odd in ("x-already", ".hidden", "a b", "a/b", "中文", "a" * 129, "x-" + "0" * 32):
        out = bridge.command_op_id(odd)
        assert out == "x-" + hashlib.sha256(odd.encode("utf-8")).hexdigest()[:32], odd
        assert ENGINE_OP_ID_RE.match(out)
    assert bridge.command_op_id("a" * 128) == "a" * 128
    assert bridge.command_op_id(child) == hashed                                     # 同一个操作号总是换成同一个


def test_new_kernel_boot_id():
    first, second = bridge.new_kernel_boot_id(), bridge.new_kernel_boot_id()
    assert first != second and re.fullmatch(r"k[0-9a-f]{32}", first)
    assert not first.startswith("stub-")


# ---------------------------------------------------------------- 写入方的锁


def test_writer_lock_is_exclusive_until_released(layout):
    lock = bridge.acquire_writer_lock(layout)
    assert layout.writer_lock.is_file() and lock.held
    with pytest.raises(OSError):
        bridge.acquire_writer_lock(layout)                           # 另一个内核：拿不到
    lock.release()
    lock.release()                                                   # 可以重复释放
    assert not lock.held and layout.writer_lock.is_file()            # 锁文件留着
    again = bridge.acquire_writer_lock(layout)
    again.release()


def test_writer_lock_needs_the_control_directory(tmp_path):
    with pytest.raises(OSError):
        bridge.acquire_writer_lock(bridge.bridge_layout(tmp_path / "missing"))
    assert not (tmp_path / "missing").exists()


def test_engine_ignores_the_lock_file(layout, clock):
    """锁文件在 control/ 里、名字以 . 开头：引擎列指令目录时看不到它。"""
    lock = bridge.acquire_writer_lock(layout)
    try:
        engine = FakeEngine(layout.root, now_ms=clock.now_ms)
        assert engine.poll_once() == 0 and engine.seen == []
    finally:
        lock.release()


# ---------------------------------------------------------------- 指令文件


def test_constants():
    assert COMMAND_KINDS == ("close_one", "partial_close", "close_all", "switch_model", "reset_symbol",
                             "clear_open_hold")                        # 第二阶段 K-2 第 4 条
    assert (ACK_POLL_S, ACK_WAIT_S, EXPIRY_MARGIN_S) == (1.0, 60.0, 5.0)


async def test_file_name_sequence_and_the_nine_keys(channel, layout, clock):
    sent = await channel.send(op_id=CONSOLE_OP_ID, kind="close_one", operator="alice", wait_s=60, symbol="EULUSDT",
                              side="long")
    assert isinstance(sent, SentCommand) and sent.reused is False
    assert sent.command_op_id == CONSOLE_OP_ID
    assert sent.path == layout.commands / f"000001-{CONSOLE_OP_ID}.json"
    assert (sent.created_ms, sent.expires_ms) == (T0, T0 + 55_000)
    command = read_json(sent.path)
    assert list(command) == COMMAND_KEYS                                              # 恰好九个键
    assert command == {"op_id": CONSOLE_OP_ID, "kind": "close_one", "symbol": "EULUSDT", "side": "long",
                       "fraction": None, "model": None, "operator": "alice", "created_ms": T0,
                       "expires_ms": T0 + 55_000}

    clock.advance(1000)
    second = await channel.send(op_id="op-2", kind="partial_close", operator="bob", wait_s=60, symbol="ZKUSDT",
                                side="short", fraction=0.25)
    assert second.path.name == "000002-op-2.json"
    command = read_json(second.path)
    assert list(command) == COMMAND_KEYS and command["fraction"] == 0.25 and command["created_ms"] == T0 + 1000

    third = await channel.send(op_id="op-3", kind="close_all", operator="bob", wait_s=120)
    command = read_json(third.path)
    assert third.path.name == "000003-op-3.json" and third.expires_ms == third.created_ms + 115_000
    assert command["symbol"] is None and command["side"] is None and command["fraction"] is None

    fourth = await channel.send(op_id="op-4", kind="switch_model", operator="bob", wait_s=60, model="m2")
    assert read_json(fourth.path)["model"] == "m2" and fourth.path.name == "000004-op-4.json"
    fifth = await channel.send(op_id="op-5", kind="reset_symbol", operator="bob", wait_s=60, symbol="EULUSDT")
    assert read_json(fifth.path)["kind"] == "reset_symbol"
    assert command_files(layout) == [f"000001-{CONSOLE_OP_ID}.json", "000002-op-2.json", "000003-op-3.json",
                                     "000004-op-4.json", "000005-op-5.json"]
    assert leftovers(layout) == []


async def test_sequence_continues_after_archived_and_foreign_commands(channel, layout):
    write_json(layout.commands_done / "000007-old.json", {"op_id": "old"})          # 引擎归档过的
    write_json(layout.commands / "000009-0f0f.json", {"op_id": "0f0f"})             # 替身的 command 子命令写的
    (layout.commands / ".000050-x.json.1.2.tmp").write_text("{}")                   # 临时文件：不算
    (layout.commands / "notes.txt").write_text("x")
    sent = await channel.send(op_id="op-1", kind="close_all", operator="alice", wait_s=60)
    assert sent.path.name == "000010-op-1.json"


async def test_ids_with_a_colon_are_hashed_in_the_file_name_and_content(channel, layout):
    child = f"{CONSOLE_OP_ID}:ca"
    sent = await channel.send(op_id=child, kind="close_all", operator="alice", wait_s=60)
    expected = "x-" + hashlib.sha256(child.encode("utf-8")).hexdigest()[:32]
    assert sent.command_op_id == expected and sent.path.name == f"000001-{expected}.json"
    assert read_json(sent.path)["op_id"] == expected
    assert ENGINE_OP_ID_RE.match(read_json(sent.path)["op_id"])


async def test_unknown_kind_is_a_programming_error(channel, layout):
    for kind in ("dry_inject_position", "open", ""):
        with pytest.raises(ValueError):
            await channel.send(op_id="op-1", kind=kind, operator="alice", wait_s=60)
    assert command_files(layout) == []


async def test_resending_the_same_operation_writes_nothing(channel, layout, clock):
    first = await channel.send(op_id="op-1", kind="close_one", operator="alice", wait_s=60, symbol="EULUSDT",
                               side="long")
    clock.advance(7000)
    again = await channel.send(op_id="op-1", kind="close_one", operator="alice", wait_s=60, symbol="EULUSDT",
                               side="long")
    assert again.reused is True and again.command_op_id == "op-1" and again.path == first.path
    assert (again.created_ms, again.expires_ms) == (first.created_ms, first.expires_ms)   # 还是第一次的时间
    assert command_files(layout) == ["000001-op-1.json"]

    engine = FakeEngine(layout.root, now_ms=clock.now_ms)                           # 引擎执行并归档
    assert engine.poll_once() == 1 and command_files(layout) == []
    archived = await channel.send(op_id="op-1", kind="close_one", operator="alice", wait_s=60, symbol="EULUSDT",
                                  side="long")
    assert archived.reused is True and archived.path == layout.commands_done / "000001-op-1.json"
    assert command_files(layout) == []

    (layout.commands_done / "000001-op-1.json").unlink()                            # 只剩回执也算发过
    only_ack = await channel.send(op_id="op-1", kind="close_one", operator="alice", wait_s=60, symbol="EULUSDT")
    assert only_ack.reused is True and command_files(layout) == []
    assert engine.executed == ["op-1"]


async def test_op_id_abc_is_not_confused_with_foo_abc(channel, layout):
    """「同号」是取出操作号后做相等比较：操作号允许带 -，不能按「以 -abc.json 结尾」判。"""
    other = await channel.send(op_id="foo-abc", kind="close_all", operator="alice", wait_s=60)
    write_json(layout.commands_done / "000002-bar-abc.json", {"op_id": "bar-abc"})
    write_json(layout.commands / "000003-foo-abc.json", read_json(other.path))      # 约定里举的那个文件名
    sent = await channel.send(op_id="abc", kind="close_all", operator="alice", wait_s=60)
    assert sent.reused is False and sent.path.name == "000004-abc.json"
    assert read_json(sent.path)["op_id"] == "abc"
    assert (await channel.send(op_id="abc", kind="close_all", operator="alice", wait_s=60)).reused is True
    assert (await channel.send(op_id="bc", kind="close_all", operator="alice", wait_s=60)).reused is False
    assert (await channel.send(op_id="foo", kind="close_all", operator="alice", wait_s=60)).reused is False


async def test_concurrent_sends_get_distinct_numbers(channel, layout):
    sent = await asyncio.gather(*(channel.send(op_id=f"op-{i}", kind="close_all", operator="alice", wait_s=60)
                                  for i in range(8)))
    numbers = sorted(int(s.path.name.split("-", 1)[0]) for s in sent)
    assert numbers == list(range(1, 9)) and len(command_files(layout)) == 8
    assert leftovers(layout) == []


async def test_numbering_waits_for_the_control_directory_lock(channel, layout):
    """取号和写文件在 control/ 目录的排他锁里做：替身的 command 子命令拿着锁时，内核等它。"""
    fd = os.open(layout.control, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        task = asyncio.ensure_future(channel.send(op_id="op-1", kind="close_all", operator="alice", wait_s=60))
        await asyncio.sleep(0.2)
        assert not task.done() and command_files(layout) == []
        write_json(layout.commands / "000001-stub.json", {"op_id": "stub"})         # 替身在锁里写了它的指令
    finally:
        os.close(fd)
    sent = await asyncio.wait_for(task, 5)
    assert sent.path.name == "000002-op-1.json"


async def test_unwritable_directory_raises_oserror_and_leaves_no_temp_file(channel, layout):
    os.chmod(layout.commands, 0o500)
    try:
        with pytest.raises(OSError):
            await channel.send(op_id="op-1", kind="close_all", operator="alice", wait_s=60)
    finally:
        os.chmod(layout.commands, 0o700)
    assert command_files(layout) == [] and leftovers(layout) == []
    sent = await channel.send(op_id="op-1", kind="close_all", operator="alice", wait_s=60)   # 锁没有留下：还能发
    assert sent.reused is False and sent.path.name == "000001-op-1.json"


async def test_failed_rename_raises_oserror_and_removes_the_temp_file(channel, layout, monkeypatch):
    seen = []

    def failing_replace(src, dst):
        seen.append(os.path.basename(src))
        assert os.path.exists(src)
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(writer_module.os, "replace", failing_replace)
    with pytest.raises(OSError):
        await channel.send(op_id="op-1", kind="close_all", operator="alice", wait_s=60)
    monkeypatch.undo()
    assert len(seen) == 1 and seen[0].startswith(".000001-op-1.json.") and seen[0].endswith(".tmp")
    assert command_files(layout) == [] and leftovers(layout) == []
    assert (await channel.send(op_id="op-1", kind="close_all", operator="alice", wait_s=60)).reused is False


async def test_missing_control_directory_is_recreated_or_reported(tmp_path, clock):
    layout = bridge.bridge_layout(tmp_path / "fresh")
    sent = await CommandChannel(layout=layout, clock=clock).send(op_id="op-1", kind="close_all", operator="a",
                                                                wait_s=60)
    assert sent.path.is_file()
    blocked = tmp_path / "blocked"
    blocked.write_text("a file where the bridge directory should be")
    with pytest.raises(OSError):
        await CommandChannel(layout=bridge.bridge_layout(blocked), clock=clock).send(
            op_id="op-1", kind="close_all", operator="a", wait_s=60)


# ---------------------------------------------------------------- 回执


async def test_read_ack_returns_only_json_objects(channel, layout):
    assert await channel.read_ack("op-1") is None                                    # 不存在
    (layout.acks / "op-1.json").write_text("{\"status\": \"o")
    assert await channel.read_ack("op-1") is None                                    # 读不懂
    write_json(layout.acks / "op-1.json", ["not", "an", "object"])
    assert await channel.read_ack("op-1") is None                                    # 不是对象
    write_json(layout.acks / "op-1.json", {"op_id": "op-1", "status": "ok"})
    assert await channel.read_ack("op-1") == {"op_id": "op-1", "status": "ok"}
    write_json(layout.control / "settings.json", {"gate": "running"})
    for bad in ("../settings", "", ".", "a/b", None):                                # 不能当文件名的操作号
        assert await channel.read_ack(bad) is None


async def test_wait_ack_returns_as_soon_as_the_engine_answers(channel, layout, clock):
    """结局一：时限内等到回执。"""
    per_position = [{"symbol": "EULUSDT", "side": "long", "result": "closed", "order_id": "dry-1", "reason": None,
                     "remaining_amount": 0.0}]
    script = {"op-1": {"status": "ok", "per_position": per_position, "delay_s": 0.15}}
    async with FakeEngine(layout.root, now_ms=clock.now_ms, script=script) as engine:
        sent = await channel.send(op_id="op-1", kind="close_one", operator="alice", wait_s=60, symbol="EULUSDT",
                                  side="long")
        started = time.monotonic()
        ack = await channel.wait_ack(sent.command_op_id, wait_s=5, poll_s=0.05)
        waited = time.monotonic() - started
    assert 0.1 <= waited < 3
    assert list(ack) == ["op_id", "kind", "status", "reason", "per_position", "warnings", "finished_ms", "mode"]
    assert ack["status"] == "ok" and ack["kind"] == "close_one" and ack["per_position"] == per_position
    assert ack["mode"] == "dry" and ack["finished_ms"] == T0
    assert engine.executed == ["op-1"] and engine.seen[0]["symbol"] == "EULUSDT"
    assert command_files(layout) == [] and os.listdir(layout.commands_done) == ["000001-op-1.json"]


async def test_wait_ack_gives_up_after_the_limit(channel, layout, clock):
    """结局二：到时限还没有回执（引擎不在，或它不回）。"""
    async with FakeEngine(layout.root, now_ms=clock.now_ms, script={"close_all": {"silent": True}}) as engine:
        sent = await channel.send(op_id="op-1", kind="close_all", operator="alice", wait_s=60)
        started = time.monotonic()
        assert await channel.wait_ack(sent.command_op_id, wait_s=0.3, poll_s=0.05) is None
        waited = time.monotonic() - started
    assert 0.25 <= waited < 2
    assert engine.executed == [] and command_files(layout) == ["000001-op-1.json"]    # 指令还留在原地
    assert await channel.wait_ack("nobody-sent-this", wait_s=0, poll_s=0.05) is None  # 时限是 0：只看一眼


async def test_wait_ack_returns_an_existing_ack_at_once_and_engine_statuses_pass_through(channel, layout, clock):
    """结局三：回执已经在了（重发、内核重启后收尾），以及引擎拒绝、过期的回执原样交回。"""
    write_json(layout.acks / "op-0.json", {"op_id": "op-0", "status": "partial", "reason": "some_failed"})
    started = time.monotonic()
    ack = await channel.wait_ack("op-0", wait_s=30)
    assert time.monotonic() - started < 1 and ack["status"] == "partial"

    script = {"switch_model": {"status": "refused", "reason": "model_not_supported", "warnings": ["model: m3"]}}
    async with FakeEngine(layout.root, now_ms=clock.now_ms, script=script):
        refused = await channel.send(op_id="op-1", kind="switch_model", operator="alice", wait_s=60, model="m2")
        ack = await channel.wait_ack(refused.command_op_id, wait_s=5, poll_s=0.05)
        assert (ack["status"], ack["reason"], ack["warnings"]) == ("refused", "model_not_supported", ["model: m3"])

        stale = await channel.send(op_id="op-2", kind="close_all", operator="alice", wait_s=3)   # 过期时间在过去
        assert stale.expires_ms == stale.created_ms - 2000
        clock.advance(1)
        ack = await channel.wait_ack(stale.command_op_id, wait_s=5, poll_s=0.05)
        assert (ack["status"], ack["reason"]) == ("expired", "expired")

        not_yet = await channel.send(op_id="op-3", kind="close_all", operator="alice", wait_s=60)
        clock.advance(54_999)                                                        # 还差一点才过期：照常执行
        ack = await channel.wait_ack(not_yet.command_op_id, wait_s=5, poll_s=0.05)
        assert ack["status"] == "ok"


async def test_wait_ack_ignores_a_half_written_ack_until_it_is_complete(channel, layout):
    (layout.acks / "op-1.json").write_text("{\"op_id\": \"op-1\", \"stat")

    async def finish_later():
        await asyncio.sleep(0.15)
        write_json(layout.acks / "op-1.json", {"op_id": "op-1", "status": "ok"})

    task = asyncio.ensure_future(finish_later())
    ack = await channel.wait_ack("op-1", wait_s=5, poll_s=0.05)
    await task
    assert ack == {"op_id": "op-1", "status": "ok"}


# ---------------------------------------------------------------- 还在等引擎处理的指令（R26）

PENDING_KEYS = {"op_id", "kind", "symbol", "side", "expires_ms"}
CLOSE_KINDS = ("close_one", "partial_close")


async def send_close(channel, op_id: str, *, kind: str = "close_one", symbol: str = "EULUSDT", side: str = "long",
                     wait_s: float = 60):
    return await channel.send(op_id=op_id, kind=kind, operator="alice", wait_s=wait_s, symbol=symbol, side=side,
                              fraction=0.5 if kind == "partial_close" else None)


async def test_pending_finds_an_unacked_unexpired_command_by_its_op_id(channel, layout, clock):
    assert await channel.pending(command_op_id="op-1") is None                       # 目录是空的
    sent = await send_close(channel, "op-1")

    found = await channel.pending(command_op_id="op-1")

    assert set(found) == PENDING_KEYS
    assert found == {"op_id": "op-1", "kind": "close_one", "symbol": "EULUSDT", "side": "long",
                     "expires_ms": sent.expires_ms}
    assert await channel.pending(command_op_id="op-2") is None                       # 别的操作号
    assert await channel.pending(command_op_id="1") is None                          # 同号照 _scan 的判法，不按结尾匹配
    assert command_files(layout) == ["000001-op-1.json"] and leftovers(layout) == []  # 只读：什么都没写


async def test_pending_by_op_id_uses_the_hashed_id_of_the_file_name(channel, layout):
    await channel.send(op_id="stop-1:ca", kind="close_all", operator="alice", wait_s=120)
    cid = bridge.command_op_id("stop-1:ca")

    found = await channel.pending(command_op_id=cid)

    assert found["op_id"] == cid and found["kind"] == "close_all"
    assert await channel.pending(command_op_id="stop-1:ca") is None


async def test_pending_stops_at_the_expiry_the_engine_uses(channel, clock):
    sent = await send_close(channel, "op-1")
    assert sent.expires_ms == T0 + 55_000

    clock.set(sent.expires_ms)                                                       # 引擎：now > expires_ms 才算过期
    assert (await channel.pending(command_op_id="op-1"))["expires_ms"] == sent.expires_ms
    clock.set(sent.expires_ms + 1)
    assert await channel.pending(command_op_id="op-1") is None
    assert await channel.pending(symbol="EULUSDT", side="long", kinds=CLOSE_KINDS) is None


async def test_pending_ignores_acked_and_archived_commands(channel, layout, clock):
    await send_close(channel, "op-acked")
    await send_close(channel, "op-done")
    write_json(layout.acks / "op-acked.json", {"op_id": "op-acked", "status": "ok"})  # 回执写了、还没归档的那一刻
    os.makedirs(layout.commands_done)
    os.replace(layout.commands / "000002-op-done.json", layout.commands_done / "000002-op-done.json")

    assert await channel.pending(command_op_id="op-acked") is None
    assert await channel.pending(command_op_id="op-done") is None                    # done/ 里的不算
    assert await channel.pending(symbol="EULUSDT", side="long", kinds=CLOSE_KINDS) is None


async def test_pending_by_position_compares_symbol_side_and_kind(channel, layout, clock):
    await send_close(channel, "op-short", side="short")
    await send_close(channel, "op-other", symbol="TIAUSDT")
    await channel.send(op_id="op-all", kind="close_all", operator="alice", wait_s=120)
    await channel.send(op_id="op-reset", kind="reset_symbol", operator="alice", wait_s=60, symbol="EULUSDT",
                       side="long")

    assert await channel.pending(symbol="EULUSDT", side="long", kinds=CLOSE_KINDS) is None

    await send_close(channel, "op-part", kind="partial_close")
    await send_close(channel, "op-close")
    found = await channel.pending(symbol="EULUSDT", side="long", kinds=CLOSE_KINDS)
    assert found["op_id"] == "op-part" and found["kind"] == "partial_close"          # 多条时取序号最小的
    assert (await channel.pending(symbol="EULUSDT", side="short", kinds=CLOSE_KINDS))["op_id"] == "op-short"
    assert (await channel.pending(symbol="EULUSDT", side="long", kinds=("close_one",)))["op_id"] == "op-close"
    assert await channel.pending(symbol="EUL/USDT", side="long", kinds=CLOSE_KINDS) is None   # 币种按原始代码比
    assert await channel.pending(symbol="EULUSDT", side="LONG", kinds=CLOSE_KINDS) is None    # 方向按小写比


async def test_pending_skips_files_it_cannot_use(channel, layout, clock):
    (layout.commands / "000001-op-half.json").write_text("{\"op_id\": \"op-half\", \"kin")   # 读不懂
    write_json(layout.commands / "000002-op-list.json", ["not", "an", "object"])            # 不是对象
    write_json(layout.commands / "000003-op-noexp.json", {"op_id": "op-noexp", "kind": "close_one",
                                                          "symbol": "EULUSDT", "side": "long"})
    write_json(layout.commands / "000004-op-badexp.json", {"op_id": "op-badexp", "kind": "close_one",
                                                           "symbol": "EULUSDT", "side": "long",
                                                           "expires_ms": True})
    (layout.commands / ".000005-op-tmp.json.1.2.tmp").write_text("{}")                      # 临时文件
    (layout.commands / "notes.txt").write_text("x")

    for op_id in ("op-half", "op-list", "op-noexp", "op-badexp", "op-tmp"):
        assert await channel.pending(command_op_id=op_id) is None
    assert await channel.pending(symbol="EULUSDT", side="long", kinds=CLOSE_KINDS) is None

    await send_close(channel, "op-good")                                             # 坏文件不挡后面的好文件
    assert (await channel.pending(symbol="EULUSDT", side="long", kinds=CLOSE_KINDS))["op_id"] == "op-good"


async def test_pending_tolerates_a_command_archived_during_the_scan(channel, layout, monkeypatch):
    await send_close(channel, "op-1")
    await send_close(channel, "op-2")
    read = writer_module._read_json

    def archive_then_read(path):
        """引擎在内核列完目录之后、读这个文件之前把它归档走了。"""
        path = Path(path)
        if path.name == "000001-op-1.json" and path.exists():
            os.makedirs(layout.commands_done, exist_ok=True)
            os.replace(path, layout.commands_done / path.name)
        return read(path)

    monkeypatch.setattr(writer_module, "_read_json", archive_then_read)

    found = await channel.pending(symbol="EULUSDT", side="long", kinds=CLOSE_KINDS)

    assert found["op_id"] == "op-2"
    assert await channel.pending(command_op_id="op-1") is None


async def test_pending_without_a_commands_directory_is_none_and_an_unreadable_one_raises(tmp_path, clock):
    layout = bridge.bridge_layout(tmp_path / "bridge")
    channel = CommandChannel(layout=layout, clock=clock)
    assert await channel.pending(command_op_id="op-1") is None                       # 目录还没有：没有指令
    assert not layout.commands.exists()                                              # 查询不建目录

    layout.control.mkdir(parents=True)
    layout.commands.write_text("不是目录")
    with pytest.raises(OSError):                                                     # 读不了：交给调用方决定
        await channel.pending(command_op_id="op-1")
    with pytest.raises(OSError):
        await channel.pending(symbol="EULUSDT", side="long", kinds=CLOSE_KINDS)


async def test_pending_does_not_wait_for_the_control_directory_lock(channel, layout):
    await send_close(channel, "op-1")
    fd = os.open(layout.control, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)                                               # 别的写入方正拿着取号的锁
        found = await asyncio.wait_for(channel.pending(command_op_id="op-1"), 5)
    finally:
        os.close(fd)
    assert found["op_id"] == "op-1"


async def test_the_facade_forwards_pending_command_to_the_channel(channel, layout, clock):
    facade = bridge.EngineBridge(layout=layout, clock=clock, reader=None, writer=None, commands=channel,
                                 config_get=lambda key: None, lists=None, kernel_boot_id="k" + "ab" * 16)
    sent = await send_close(channel, "op-1", kind="partial_close")

    assert await facade.pending_command(command_op_id="op-1") == {
        "op_id": "op-1", "kind": "partial_close", "symbol": "EULUSDT", "side": "long", "expires_ms": sent.expires_ms}
    assert (await facade.pending_command(symbol="EULUSDT", side="long", kinds=CLOSE_KINDS))["op_id"] == "op-1"
    assert await facade.pending_command(symbol="EULUSDT", side="short", kinds=CLOSE_KINDS) is None

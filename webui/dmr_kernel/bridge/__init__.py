"""桥接（第 4 层；引擎模式专用）：内核和 bit/ 多币种引擎之间的通道。

桥接目录是两个进程之间唯一的通道：内核往里写设置（``control/settings.json``）、名单（``control/watchlist.json``）和
指令（``control/commands/``），引擎往里写回执（``control/acks/``）、指向文件（``engine_current.json``）和它自己的账本
（``engine.sqlite`` / ``engine_dry.sqlite``，引擎独占写，内核只读打开）。

内核不导入引擎的任何模块：目录布局、原子写、币种写法的换算都在这个包里另写一份，写法和引擎一侧的读取器
（引擎的 ``control_reader.py``）逐条对应。

本文件：目录布局、币种和编号的换算、写入方的独占锁，以及门面 ``EngineBridge``（装配层造一个，接口层、操作层、
调度层都经它用引擎的数据）。写文件在 ``writer.py``，读账本在 ``ledger.engine_reader``。
"""
from __future__ import annotations

import asyncio
import fcntl
import hashlib
import os
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dmr_kernel.core.clock import Clock
from dmr_kernel.ledger.engine_reader import EngineLedgerUnavailable, EnginePointer, EngineSnapshot

__all__ = [
    "ENGINE_LOST_MS", "BridgeLayout", "EngineBridge", "EngineLedgerUnavailable", "EnginePointer", "EngineSnapshot",
    "WriterLock", "acquire_writer_lock", "bridge_layout", "command_op_id", "new_kernel_boot_id", "position_id",
    "to_engine_symbol", "to_raw_symbol",
]

ENGINE_LOST_MS = 60_000          # 引擎心跳超过这么久没有更新就算失联；只在这里定义一次，views.py、watch.py 从这里导入
ENGINE_READ_SLOTS = 4            # EngineBridge.read 同时最多几个线程在读账本（P4 §4.3）

_QUOTE = "USDT"
_ENGINE_OP_ID_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}$")   # 引擎接受的操作号（它拿来当回执文件名）
_HASHED_PREFIX = "x-"


# ---------------------------------------------------------------- 目录布局


@dataclass(frozen=True)
class BridgeLayout:
    root: Path
    control: Path
    settings: Path
    watchlist: Path
    commands: Path
    commands_done: Path
    acks: Path
    pointer: Path
    db_live: Path
    db_dry: Path
    writer_lock: Path


def bridge_layout(bridge_dir: Path) -> BridgeLayout:
    """桥接目录里各文件的绝对路径。纯函数，不访问文件系统。和引擎一侧的同名函数逐项对应
    （``writer_lock`` 是内核自己的；引擎的 ``stub_overrides`` 内核不用）。"""
    root = Path(os.path.abspath(os.fspath(bridge_dir)))
    control = root / "control"
    commands = control / "commands"
    return BridgeLayout(
        root=root,
        control=control,
        settings=control / "settings.json",
        watchlist=control / "watchlist.json",
        commands=commands,
        commands_done=commands / "done",
        acks=control / "acks",
        pointer=root / "engine_current.json",
        db_live=root / "engine.sqlite",
        db_dry=root / "engine_dry.sqlite",
        writer_lock=control / ".kernel_writer.lock",
    )


# ---------------------------------------------------------------- 币种和编号


def to_engine_symbol(raw: str) -> str | None:
    """``CYSUSDT`` → ``CYS/USDT``。不是以 USDT 结尾、或前半段不是纯字母数字时返回 None（和引擎的判法相同）。"""
    if not isinstance(raw, str) or not raw.endswith(_QUOTE):
        return None
    base = raw[: -len(_QUOTE)]
    if not base or not base.isalnum():
        return None
    return f"{base}/{_QUOTE}"


def to_raw_symbol(engine_symbol: str) -> str:
    """``CYS/USDT`` 或 ``CYS/USDT:USDT`` → ``CYSUSDT``（先按 ``:`` 截断，再去掉 ``/``）。"""
    return str(engine_symbol).split(":", 1)[0].replace("/", "")


def position_id(program: str, engine_symbol: str, side: str, entry_ms: int | None) -> int:
    """引擎持仓的编号：由程序、币种（引擎写法）、方向、开仓时间算出的 48 位整数（JSON 里不丢精度）。

    把开仓时间算进去，同一个币平掉再开的仓编号不同，旧页面上的「编号 + 版本」指不到新仓上。"""
    text = f"{program}|{engine_symbol}|{side}|{entry_ms or 0}"
    return int.from_bytes(hashlib.sha256(text.encode("utf-8")).digest()[:6], "big")


def command_op_id(op_id: str) -> str:
    """内核的操作号 → 指令文件里的操作号。

    引擎只接受字母、数字、``_``、``-``、``.``（不能以 ``.`` 开头），而内核的操作号允许带 ``:``。
    合格并且不以 ``x-`` 开头的原样用；其余换成 ``x-`` 加摘要的前 32 位。"""
    if _ENGINE_OP_ID_RE.match(op_id) and not op_id.startswith(_HASHED_PREFIX):
        return op_id
    return _HASHED_PREFIX + hashlib.sha256(op_id.encode("utf-8")).hexdigest()[:32]


def new_kernel_boot_id() -> str:
    """内核每次启动生成一次，写进 settings.json 的 ``kernel_boot_id``。不会以 ``stub-`` 开头（那是替身内核的写法）。"""
    return "k" + uuid.uuid4().hex


# ---------------------------------------------------------------- 写入方的独占锁


class WriterLock:
    """``control/.kernel_writer.lock`` 上的独占锁：同一个桥接目录只允许一个内核写设置。进程存活期间一直持有。"""

    def __init__(self, path: Path, fd: int) -> None:
        self.path = path
        self._fd: int | None = fd

    @property
    def held(self) -> bool:
        return self._fd is not None

    def release(self) -> None:
        """可以重复调用。锁文件留在原地，不删（删了会和另一个正在取锁的进程撞上）。"""
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def acquire_writer_lock(layout: BridgeLayout) -> WriterLock:
    """取写入方的独占锁（不等待）。拿不到抛 ``OSError``（已被别的进程占着，或锁文件建不出来）。
    不建目录：``control/`` 由装配层在这之前建好。"""
    fd = os.open(layout.writer_lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        os.close(fd)
        raise
    return WriterLock(layout.writer_lock, fd)


# ---------------------------------------------------------------- 门面


@dataclass
class EngineBridge:
    """门面：装配层造一个，挂在 ``app.state.engine``、``OpsDeps.engine``、``EngineKernel.engine``。"""

    layout: BridgeLayout
    clock: Clock
    reader: Any                                       # ledger.engine_reader.EngineReader
    writer: Any                                       # bridge.writer.BridgeWriter
    commands: Any                                     # bridge.writer.CommandChannel
    config_get: Callable[[str], Any]
    lists: Any                                        # bridge.writer.WatchlistSource：名单判定的唯一出口，和写入器手里的是同一个对象
    kernel_boot_id: str
    watch: Any = None                                 # bridge.watch.EngineWatch（造好之后填进来）
    rescue: Any = None                                # X1 §3.11：bridge.rescue.RescueChannel；开关没设时是 None
    _cached: EngineSnapshot | None = field(default=None, init=False, repr=False, compare=False)
    # P4 §4.3：轮询类的读共用的那一次读（同一时刻最多一个线程替轮询读快照）；列表接口的读最多 4 个同时进行
    _shared: asyncio.Future | None = field(default=None, init=False, repr=False, compare=False)
    _read_slots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(ENGINE_READ_SLOTS), init=False,
                                           repr=False, compare=False)

    # ---- L1

    async def snapshot(self, max_age_ms: int = 1000) -> EngineSnapshot:
        """引擎账本的一份快照。最近 ``max_age_ms`` 毫秒内读过就用那一份（/state 和各列表接口共用）；
        ``max_age_ms=0`` 表示必须现读。读不到时 ``available`` 为假，不抛异常。

        两类读（P4 §4.3）：轮询类（``max_age_ms > 0``）缓存不够新时，有一次共享的读正在进行就等它的结果，没有就发起一次
        并登记为共享的读，所以同一时刻最多一个线程在替轮询读快照；现读（``max_age_ms = 0``）自己读一次，不等任何人、
        也不被任何人等，读开始的时刻不早于调用的时刻。两类读完都更新缓存，但不拿更旧的一份盖掉更新的。"""
        cached = self._cached
        if cached is not None and max_age_ms > 0 and 0 <= self.clock.now_ms() - cached.read_ms < max_age_ms:
            return cached
        if max_age_ms <= 0:
            snap = await asyncio.to_thread(self.reader.snapshot)
            self._remember(snap)
            return snap
        shared = self._shared
        if shared is None or shared.done():
            shared = self._shared = asyncio.ensure_future(self._shared_read())
            shared.add_done_callback(_consume_result)
        return await asyncio.shield(shared)  # 自己被取消不影响等着同一次读的别人

    async def _shared_read(self) -> EngineSnapshot:
        snap = await asyncio.to_thread(self.reader.snapshot)
        self._remember(snap)
        return snap

    def _remember(self, snap: EngineSnapshot) -> None:
        """更新缓存：只在这一份的 ``read_ms`` 不比缓存里的旧时才换（并发的两次读，先开始的晚读完时不盖掉新的）。"""
        cached = self._cached
        if cached is None or snap.read_ms >= cached.read_ms:
            self._cached = snap

    async def read(self, method: str, /, *args: Any, **kwargs: Any) -> Any:
        """在线程里调读取器的一个方法（读取器是同步、阻塞的）。读不到时抛 ``EngineLedgerUnavailable``。
        同时最多 ``ENGINE_READ_SLOTS`` 个在读（P4 §4.3），其余的排队，不把缺省线程池占满。"""
        async with self._read_slots:
            return await asyncio.to_thread(getattr(self.reader, method), *args, **kwargs)

    async def watchlist(self) -> tuple[dict, Any]:
        """名单的判定结果：``(内容, ListView 或 None)``，就是写 watchlist.json 用的同一个出口。
        /watchlist、/state 的 list 一组、/engine/symbols 共用。"""
        return self.lists.observe()

    # ---- L2

    async def link(self) -> tuple[str, str | None]:
        """内核到引擎的链路，现读：``("ok", None)``、``("lost", 说明)``、``("missing", 原因码)``。
        切换的预检和写指令时记下的链路状态用它；/state 和各列表接口用带缓存的 ``snapshot()`` 加 ``views.link_of``。"""
        from dmr_kernel.bridge import views

        return views.link_of(await self.snapshot(max_age_ms=0), self.clock.now_ms())

    async def note(self) -> dict[str, Any]:
        """引擎注记 ``{"link", "mode", "as_of_ms", "reason"}``：每个引擎模式的列表类响应都带。"""
        from dmr_kernel.bridge import views

        return views.engine_note(await self.snapshot(), self.clock.now_ms())

    async def holdings(self) -> tuple[list[tuple[PositionRecord, dict]], list[PositionRecord]]:
        """取一次快照，从这同一份快照里给出两样：引擎的全部持仓 ``[(记录, 账本里的行)…]``（按币种、方向排序），
        和去重后的「账户有、引擎没记录」的仓位。同一笔仓因此不会两边都有。账本读不到 → ``([], [])``。

        换不成记录的行（方向不是 long / short，引擎不会写出这样的行）记一条错误日志后跳过，不拖累别的行。"""
        from dmr_kernel.bridge import views

        snap = await self.snapshot()
        if not snap.available:
            return [], []
        rows: list[tuple[PositionRecord, dict]] = []
        for row in snap.positions:
            try:
                rows.append((views.position_record(row), row))
            except Exception:
                _log.exception("引擎账本里的持仓行换不成记录，跳过：%s %s %s", row.get("symbol"), row.get("side"),
                               row.get("program"))
        rows.sort(key=lambda pair: (pair[0].symbol, pair[0].side.value))
        at_ms = snap.account.get("ts_ms") if snap.account is not None else None
        untracked: list[PositionRecord] = []
        for item in views.untracked_items(snap):
            try:
                untracked.append(views.untracked_record(item, at_ms=at_ms))
            except Exception:
                _log.exception("账户快照里的未记录仓位换不成记录，跳过：%s %s", item.get("symbol"), item.get("side"))
        return rows, untracked

    async def positions(self) -> list[tuple[PositionRecord, dict]]:
        """引擎的全部持仓 ``[(记录, 账本里的行)…]``；账本读不到是 ``[]``。"""
        return (await self.holdings())[0]

    async def untracked(self) -> list[PositionRecord]:
        """去重后的「账户有、引擎没记录」的仓位（/positions/external 用）；账本读不到是 ``[]``。"""
        return (await self.holdings())[1]

    async def position_lookup(self, position_id: int) -> tuple[PositionRecord | None, str | None]:
        """按编号找引擎的一笔持仓，现读。``(记录, None)``：找到；``(None, None)``：账本读得到但没有这个编号；
        ``(None, 原因码)``：账本读不到。做法是读出全部持仓（最多几十行）逐个算编号比较。"""
        from dmr_kernel.bridge import views

        snap = await self.snapshot(max_age_ms=0)
        if not snap.available:
            return None, snap.reason
        for row in snap.positions:
            try:
                record = views.position_record(row)
            except Exception:
                continue
            if record.id == position_id:
                return record, None
        return None, None

    async def per_position_rows(self, ack: dict | None, included: Sequence[PositionRecord]) -> list[dict[str, Any]]:
        """一键全平回执的逐仓明细 → 内核的写法。实现是纯函数 ``views.close_all_rows``，这里只是转一道
        （操作层不导入 ``bridge``，要用换算的地方都经门面）。"""
        from dmr_kernel.bridge import views

        return views.close_all_rows(ack, included)

    async def start_checks(self, active_model: Model) -> tuple[list[dict[str, Any]], EngineSnapshot]:
        """「启动」的六项自检和它们所依据的那份快照（现读）。读不到账本时快照的 ``available`` 为假。"""
        from dmr_kernel.bridge import views

        snap = await self.snapshot(max_age_ms=0)
        return views.engine_start_checks(snap, self.writer.status, self.clock.now_ms(), active_model), snap

    async def pending_command(self, *, command_op_id: str | None = None, symbol: str | None = None,
                              side: str | None = None, kinds: tuple[str, ...] = ()) -> dict | None:
        """还在等引擎处理的指令（没有回执、没过期，在 ``control/commands/`` 里）：``CommandChannel.pending`` 的转发。
        操作层的准入和启动收尾经门面问。指令目录读不了时抛 ``OSError``。"""
        return await self.commands.pending(command_op_id=command_op_id, symbol=symbol, side=side, kinds=kinds)


# ---- L2 用到的名字。放在文件末尾：L2 对这个文件只许追加，不改前面已有的行。
# 三个类型只出现在上面 L2 方法的标注里（本文件开着 ``from __future__ import annotations``，标注在运行时不求值），
# 所以只在类型检查时导入，``import dmr_kernel.bridge`` 不因此多加载账本的记录模块。
import logging  # noqa: E402
from typing import TYPE_CHECKING  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Sequence

    from dmr_kernel.core.types import Model
    from dmr_kernel.ledger.records import PositionRecord

_log = logging.getLogger(__name__)


def _consume_result(task: asyncio.Future) -> None:
    """共享的读结束时取走它的异常：等它的人都已取消时，不留下「异常从未被取走」的告警（异常照样交给还在等的人）。"""
    if not task.cancelled():
        task.exception()


# ---------------------------------------------------------------- P4 §5.2：部署标记（K4；追加在文件末尾，前面的行不动）
#
# 引擎模式的内核每次启动时在 ``control/`` 下写一个 ``kernel_current.json``（名字仿照引擎的 ``engine_current.json``）。
# 命令行的应急入口靠它认出「这台机器上的这套代码是按引擎模式部署的」，并从里面拿到运行目录、内核地址和桥接目录，
# 所以操作员的终端里一个 ``DMR_*`` 变量都不用设（读它的是 ``cli/deployment.py``，那边不导入本包，键名两边各写一份）。
# 引擎不认识这个文件：它在 ``control/`` 下、不在 ``commands/`` 里。内核退出时不删：内核死了以后正是要靠它。
# §13 M1：不放内核的启动编号（探测不用它）。

KERNEL_POINTER_FILE = "kernel_current.json"
KERNEL_POINTER_SCHEMA = 1


def kernel_pointer_path(layout: BridgeLayout) -> Path:
    """部署标记的绝对路径：``<桥接目录>/control/kernel_current.json``。纯函数。"""
    return layout.control / KERNEL_POINTER_FILE


def write_kernel_pointer(layout: BridgeLayout, settings: Any, pid: int, now_ms: int) -> Path:
    """写部署标记（同目录临时文件 + 改名，``writer.atomic_write_json``），返回它的路径。写不成时把异常原样抛给调用方。

    九个键：``schema``、``env``、``pid``、``started_ms``、``webui_root``、``var_dir``、``kernel_host``、``kernel_port``、
    ``bridge_dir``。两个目录写成绝对路径（就是内核实际在用的那两个）；``bridge_dir`` 是 ``layout.root``。
    开关设了且范围是 system 时再多一个键 ``rescue_scope``（值恒为 "system"）。"""
    from dmr_kernel.bridge.writer import atomic_write_json

    path = kernel_pointer_path(layout)
    document = {
        "schema": KERNEL_POINTER_SCHEMA,
        "env": "engine",
        "pid": int(pid),
        "started_ms": int(now_ms),
        "webui_root": os.path.abspath(os.fspath(settings.webui_root)),
        "var_dir": os.path.abspath(os.fspath(settings.var_dir)),
        "kernel_host": settings.kernel_host,
        "kernel_port": int(settings.kernel_port),
        "bridge_dir": os.fspath(layout.root),
    }
    rescue_unit = getattr(settings, "engine_rescue_unit", None)
    if rescue_unit is not None:  # X1 §4：开关设了才多一个键；没设时标记和 P4 逐字节相同（九个键）
        document["rescue_unit"] = rescue_unit
        if getattr(settings, "engine_rescue_scope", "user") == "system":  # 方案 A：系统级通道才多这一个键；user 时标记逐字节不变
            document["rescue_scope"] = "system"
    atomic_write_json(path, document)
    return path
